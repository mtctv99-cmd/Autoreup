import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from python_worker_sdk import speech_media
from python_worker_sdk.models import ClaimedTask, PermanentTaskError


class Context:
    is_aborted = False

    def register_process(self, proc):
        pass


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and ffprobe required')
class SpeechWorkerTests(unittest.TestCase):
    def test_final_preserves_native_video_and_omits_silent_cues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'input'
            source.mkdir()
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x128:r=25:d=2',
                            '-f', 'lavfi', '-i', 'aevalsrc=if(lt(t\\,1)\\,0.2*sin(440*2*PI*t)\\,0):s=48000:d=2',
                            '-c:v', 'libx264', '-c:a', 'alac', str(source / 'sample.mp4')], check=True)
            worker = speech_media.LocalSpeechWorker(root / 'work', source_root=source, source_path='sample.mp4',
                                                    recognize=lambda _: [{'start_ms': 100, 'end_ms': 800, 'text': 'sample'}])
            def task(n, stage, payload, chunk=None, lane=''):
                claim = ClaimedTask(n, 'demo', stage, lane, chunk, None, str(n), 0,
                                    '00000000-0000-0000-0000-000000000001', 1, 60, 0, 0, payload)
                return worker(claim, Context()).artifacts
            source_info = {'source_path': 'sample.mp4', 'workflow_mode': 'subtitle_only'}
            with self.assertRaisesRegex(PermanentTaskError, 'STT profile'):
                task(1, 'job_init', source_info | {'num_chunks': 2, 'config': {
                    'version_id': 1, 'settings': {'stt_profile': 'mock', 'render_threads': 1},
                }})
            source_bytes = (source / 'sample.mp4').read_bytes()
            probe = task(1, 'job_init', source_info | {'num_chunks': 2})
            key = 'attempts/1/0/00000000-0000-0000-0000-000000000001/output.mp4'
            self.assertEqual(probe, {'kind': 'source_probed', 'duration_ms': 2000,
                                     'path': key, 'size_bytes': len(source_bytes)})
            staged = worker.workspace / key
            self.assertEqual(staged.read_bytes(), source_bytes)
            (source / 'sample.mp4').unlink()
            source_info |= {'source_artifact_path': key, 'source_artifacts': [
                {'path': key, 'size_bytes': len(source_bytes), 'sha256': hashlib.sha256(source_bytes).hexdigest()},
            ]}
            staged.write_bytes(source_bytes[:-1] + bytes([source_bytes[-1] ^ 1]))
            with self.assertRaisesRegex(PermanentTaskError, 'artifact checksum mismatch'):
                task(9, 'thumbnail', source_info)
            staged.unlink()
            with self.assertRaisesRegex(PermanentTaskError, 'required local file'):
                task(9, 'thumbnail', source_info)
            staged.write_bytes(source_bytes)
            thumb = task(9, 'thumbnail', source_info)
            self.assertEqual(thumb['kind'], 'thumbnail')
            self.assertTrue(thumb['path'].endswith('/output.jpg'))
            jpeg = worker.workspace / thumb['path']
            frame = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries',
                                             'stream=codec_name,width,height', '-of', 'json', str(jpeg)])
            self.assertEqual(json.loads(frame)['streams'], [{'codec_name': 'mjpeg', 'width': 160, 'height': 128}])
            transcripts, renders = [], []
            for i in range(2):
                interval = {'start_ms': i * 1000, 'end_ms': (i + 1) * 1000}
                audio = task(2 + i, 'audio_chunk', source_info | interval, i)
                transcript = task(4 + i, 'stt', {'audio': audio} | interval, i)
                transcripts.append(transcript)
                renders.append(task(6 + i, 'overlay_chunk', source_info | interval | {
                    'num_chunks': 2, 'transcript': transcript,
                }, i, 'source')['path'])
            self.assertEqual(transcripts, [
                {'kind': 'transcribed', 'segments': [{'start_ms': 100, 'end_ms': 800, 'text': 'sample'}]},
                {'kind': 'no_speech'}])
            refs = [{'path': path, 'size_bytes': (worker.workspace / path).stat().st_size,
                     'sha256': hashlib.sha256((worker.workspace / path).read_bytes()).hexdigest()} for path in renders]
            final_payload = source_info | {'inputs': renders, 'transcripts': transcripts, 'input_artifacts': refs}
            invalid = [refs[0] | {'sha256': '0' * 64}, refs[1]]
            with self.assertRaisesRegex(PermanentTaskError, 'artifact checksum'):
                task(8, 'final_concat', final_payload | {'input_artifacts': invalid}, lane='source')
            final = task(8, 'final_concat', final_payload, lane='source')
            output = worker.workspace / final['path']
            info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(output)]))
            video, audio, captions = info['streams']
            self.assertEqual((video['width'], video['height'], video['nb_frames']), (160, 128, '50'))
            self.assertEqual(audio['codec_name'], 'alac')
            self.assertEqual(captions['codec_name'], 'mov_text')
            text = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(output), '-map', '0:s', '-f', 'srt', '-'], text=True)
            self.assertEqual(text.count('sample'), 1)
            def synthesize(_, lane, output):
                with wave.open(str(output), 'wb') as stream:
                    stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    stream.writeframes(b'\x00\x10' * 8000)
                return 500
            worker.synthesize = synthesize
            translated = [{'kind': 'translated', 'segments': transcripts[0]['segments']}, transcripts[1]]
            dubbed = [task(10 + i, 'tts', {'workflow_mode':'tts_dubbed', 'start_ms':i * 1000,
                      'end_ms':(i + 1) * 1000, 'transcript': translated[i]}, i, 'source') for i in range(2)]
            final = task(12, 'final_concat', final_payload | {'workflow_mode':'tts_dubbed',
                         'transcripts':translated, 'dubbed_audio':dubbed}, lane='source')
            data = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(worker.workspace / final['path']),
                                           '-map', '0:a:0', '-f', 's16le', '-'])
            self.assertEqual(len(data), 2 * 16000 * 2)
            self.assertFalse(any(data[:3200]))
            self.assertTrue(any(data[3200:19200]))
            self.assertFalse(any(data[19200:]))

    def test_synthesized_chunk_keeps_gaps_and_rejects_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'input').mkdir()
            calls = []

            def synthesize(text, lane, output):
                calls.append((text, lane))
                with wave.open(str(output), 'wb') as stream:
                    stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    stream.writeframes(b'\x00\x10' * 3200)
                return 200

            worker = speech_media.LocalSpeechWorker(root / 'work', source_root=root / 'input',
                source_path='sample.mp4', recognize=None, synthesize=synthesize)

            def run(index, transcript):
                claim = ClaimedTask(index, 'demo', 'tts', 'vi', 0, None, 'demo:0', 0,
                                    '00000000-0000-0000-0000-000000000001', 1, 60, 0, 0,
                                    {'workflow_mode': 'tts_dubbed', 'start_ms': 2000, 'end_ms': 3000,
                                     'transcript': transcript})
                return worker(claim, Context()).artifacts

            self.assertEqual(run(1, {'kind':'no_speech'}), {'kind':'no_speech'})
            self.assertEqual(calls, [])
            with self.assertRaisesRegex(PermanentTaskError, 'does not fit'):
                run(2, {'kind':'translated', 'segments':[{'start_ms':2200,'end_ms':2300,'text':'long'}]})
            output = run(3, {'kind':'translated', 'segments':[{'start_ms':2300,'end_ms':2600,'text':'short'}]})
            self.assertEqual(output['kind'], 'dubbed_audio')
            with wave.open(str(worker.workspace / output['path']), 'rb') as audio:
                self.assertEqual((audio.getframerate(), audio.getnframes()), (16000, 16000))
                data = audio.readframes(16000)
            self.assertFalse(any(data[:9600]))
            self.assertTrue(any(data[9600:16000]))
            self.assertFalse(any(data[19200:]))

    def test_translation_preserves_timeline_and_skips_silent_provider_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'input').mkdir()
            calls = []

            def translate(texts, lane):
                calls.append((texts, lane))
                return ['Xin chào']

            worker = speech_media.LocalSpeechWorker(root / 'work', source_root=root / 'input',
                source_path='sample.mp4', recognize=None, translate=translate)

            def run(transcript):
                claim = ClaimedTask(1, 'demo', 'translate', 'vi', 0, None, 'demo:0', 0,
                                    '00000000-0000-0000-0000-000000000001', 1, 60, 0, 0,
                                    {'workflow_mode': 'subtitle_translated', 'transcript': transcript})
                return worker(claim, Context()).artifacts

            self.assertEqual(run({'kind':'no_speech'}), {'kind':'no_speech'})
            self.assertEqual(calls, [])
            self.assertEqual(run({'kind':'transcribed', 'segments':[{'start_ms':100, 'end_ms':900, 'text':'你好'}]}),
                             {'kind':'translated', 'segments':[{'start_ms':100, 'end_ms':900, 'text':'Xin chào'}]})
            self.assertEqual(calls, [(['你好'], 'vi')])
            worker.translate = lambda *_: []
            with self.assertRaisesRegex(PermanentTaskError, 'translation'):
                run({'kind':'transcribed', 'segments':[{'start_ms':100, 'end_ms':900, 'text':'你好'}]})


class SpeechContractTests(unittest.TestCase):
    def test_zero_pcm_does_not_call_recognizer(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / 'chunk.wav'
            with wave.open(str(wav), 'wb') as stream:
                stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                stream.writeframes(b'\0' * 32000)
            def unexpected(path):
                self.fail(f'recognized a digitally silent chunk: {path}')
            self.assertEqual(speech_media.recognize_chunk(wav, 2000, 3000, unexpected), [])

    def test_timestamps_are_rebased_to_source_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / 'chunk.wav'
            with wave.open(str(wav), 'wb') as stream:
                stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                stream.writeframes(b'\x01\0' * 16000)
            self.assertEqual(speech_media.recognize_chunk(wav, 2000, 3000, lambda _: [
                {'start_ms': 120, 'end_ms': 990, 'text': '你好'},
            ]), [{'start_ms': 2120, 'end_ms': 2990, 'text': '你好'}])
            for invalid in ([], [{'start_ms': -1, 'end_ms': 10, 'text': 'bad'}],
                            [{'start_ms': 100, 'end_ms': 1200, 'text': 'bad'}]):
                with self.subTest(invalid=invalid), self.assertRaises(PermanentTaskError):
                    speech_media.recognize_chunk(wav, 2000, 3000, lambda _: invalid)
