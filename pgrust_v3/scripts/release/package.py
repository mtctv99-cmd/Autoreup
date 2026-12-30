import os,argparse,datetime,gzip,hashlib,io,json,re,subprocess,tarfile,time,tomllib
from pathlib import Path
home=Path(__file__).resolve().parent
L=json.loads((home/'layout.json').read_text())
p=argparse.ArgumentParser()
p.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[3])
for k in ('bin','dist','docs'): p.add_argument('--'+k,type=Path)
p.add_argument('--rust');p.add_argument('--epoch',type=int,default=int(os.environ['SOURCE_DATE_EPOCH']) if 'SOURCE_DATE_EPOCH' in os.environ else None)
p.add_argument('--stage');p.add_argument('--add',action='append',default=[]);p.add_argument('--check',action='store_true')
a=p.parse_args(); root=a.repo.resolve();v=tomllib.loads((root/'pgrust_v3/Cargo.toml').read_text())['workspace']['package']['version'];a.stage=a.stage or v
def need(ok,msg):
 if not ok: raise SystemExit(msg)
def git(*args):return subprocess.check_output(['git','-C',root,*args]).decode().strip()
if a.epoch is None:a.epoch=int(git('log','-1','--format=%ct','HEAD'))
def sha(b):return hashlib.sha256(b).hexdigest()
def js(d):return (json.dumps(d,sort_keys=True,indent=2)+'\n').encode()
def read(base,n):
 f=base/n;need(f.is_file() and f.resolve()==base.resolve()/n and not f.is_symlink(),'Missing or redirected '+n);return f.read_bytes()
# Overlay for a provisioned sever installation. Keep unrelated legacy code and state out.
overlay={"sever/"+n+".py" for n in ("api/routes/external_upload", "config/static", "external_upload", "services/publish_service", "upload_queue/oauth_tokens", "upload_queue/worker", "version")}
overlay_tests={"sever/tests/test_external_upload_runtime.py"}
need({n for n in L['linux'] if n.startswith('sever/')}==overlay,'Review sever runtime overlay')
need({n for n in list(L['source'])+L['extra']+a.add if n.startswith('sever/')}==overlay|overlay_tests,'Review sever source overlay')
scope=['pgrust_v3','fontend_v3',*sorted(overlay|overlay_tests)];tracked=set(git('ls-files',*scope).splitlines());new=set(git('ls-files','--others','--exclude-standard',*scope).splitlines());changed=set(git('diff','--name-only','HEAD','--',*scope).splitlines())
base=set(L['source']);extra=set(L['extra']+a.add)-base
need(base<=tracked,'Missing tracked '+str(base-tracked));need(extra<=tracked|new,'Missing extras '+str(extra-tracked-new))
for n in extra:
 if n in overlay|overlay_tests: continue
 need(re.fullmatch(r'(?:pgrust_v3/(?:crates|tests|scripts|docs|deploy|evidence|migrations|experiments|python_worker_sdk)|fontend_v3/(?:src|tests))/(?:[\w-]+/)*(?:Dockerfile|\.gitignore|[\w.-]+\.(?:rs|py|md|ts|tsx|mjs|sql|sh|ps1|service|conf|json|env\.example))',n) and not re.search(r'(?i)(target|node_modules|__pycache__|/dist/|secret|credential|scratch|/tmp/|\.env\.(?!example$))',n),'Review extra '+n)
captures=L['captures']
need(not set(captures)&(base|extra|set(L['linux'])|set(L['vendor'])), 'Capture must be source only')
need(set(captures)<=tracked|new,'Missing capture')
unknown={n for n in new|changed if n not in base|extra|set(captures) and n not in L['excluded']}
need(not (set(L['excluded']) & (base|extra|set(captures))), 'Excluded path selected')
need(set(L['linux'])<=base|extra|set(L['vendor']), 'Unresolved runtime entry')
s={n:read(root,n) for n in sorted(base|extra)}
for n,b in s.items():
 if not n.endswith('.woff2'):s[n]=b.replace(b'\r\n',b'\n')
for n,h in captures.items():
 need(re.fullmatch(r'pgrust_v3/experiments/[a-z_]+/(?:comparison[.]png|(?:results|metrics|merge_metrics|timeline)[.]json|(?:legacy|rust)[.]txt)',n),'Review capture '+n)
 b=read(root,n);need(sha(b)==h,'Capture mismatch '+n);s[n]=b
print('Verified pinned source-only captures',len(captures))
l={n:s[n] for n in L['linux'] if n in s}
for n in extra:
 if not Path(n).name.startswith('test_') and n.startswith(('pgrust_v3/deploy/','pgrust_v3/docs/','pgrust_v3/migrations/','pgrust_v3/evidence/')):l[n]=s[n]
for n,h in L['vendor'].items():
 l[n]=read(root,n);need(sha(l[n])==h,'Engine mismatch '+n)
migrations={n for n in l if n.startswith('pgrust_v3/migrations/')}
need(sorted(int(Path(n).name[:4]) for n in migrations)==list(range(1,23)) and migrations=={n for n in s if n.startswith('pgrust_v3/migrations/')},'Review migration set')
need(b'CURRENT_SCHEMA_VERSION: i32 = 22;' in s['pgrust_v3/crates/control_plane/src/store/postgres/migrations.rs'],'Wrong schema version')
need(all(Path(n).name.encode() in s['pgrust_v3/crates/control_plane/src/store/postgres/migrations.rs'] for n in migrations),'Migration registration mismatch')
print('Epoch',a.epoch,'source bytes',sum(map(len,s.values())),'runtime bytes',sum(map(len,l.values())),'migrations',len(migrations))
print('Sources',len(s),'engine',len(L['vendor']),'runtime before additions',len(l))
need(not unknown,'Review omitted paths '+str(unknown))
def archive_mode(kind,n):
 return 0o755 if n.startswith('pgrust_v3/bin/') or n.endswith('.sh') else L[kind].get(n,0o644)
for kind,files in [('source',s),('linux',l)]:
 for suffix in ('deploy/sep_tiger.py','deploy/worker_manager.py','deploy/htdemucs.py','crates/delivery/sever_upload.py','scripts/bili_scanner.py'):
  n='pgrust_v3/'+suffix
  need(n in files and files[n].startswith(b'#!') and archive_mode(kind,n)==0o755,'Invalid entrypoint '+kind+' '+n)
print('Verified source and Linux worker script modes 0755')
unit=l['pgrust_v3/deploy/autoreup-workers.service']
need(b'ExecStart=/opt/autoreup/pgrust_v3/bin/worker_supervisor --bin-dir /opt/autoreup/pgrust_v3/bin' in unit, 'Supervisor service path mismatch')
need(b'ExecStartPre=/opt/autoreup/pgrust_v3/bin/worker_supervisor --check --bin-dir /opt/autoreup/pgrust_v3/bin' in unit, 'Supervisor preflight mismatch')
need(b'ExecStart=/usr/bin/python' not in unit and b'TimeoutStopSec=3700' in unit and b'KillMode=mixed' in unit, 'Supervisor lifecycle mismatch')
print('Verified native supervisor service and packaged bin directory contract')
if a.check:raise SystemExit(0)
need(a.bin and a.dist and a.docs and re.fullmatch(r'\d+\.\d+\.\d+',a.rust or ''),'Supply --bin --dist --docs --rust')
need(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]*',a.stage),'Invalid stage');out=home/a.stage
for n in ('package.json','package-lock.json'):need(json.loads(s['fontend_v3/'+n])['version']==v,'UI version mismatch')
for prefix in ('pgrust_v3/','pgrust_v3/crates/ai_engines_linux/inpaint_lama_bin/'):
 m=tomllib.loads(s[prefix+'Cargo.toml'].decode());need((m['workspace']['package'] if 'package' in m.get('workspace', {}) else m['package'])['version']==v,'Cargo version mismatch')
 need(any(x['version']==v and 'source' not in x for x in tomllib.loads(s[prefix+'Cargo.lock'].decode())['package']),'Lock mismatch')
for name in 'control_plane discovery_worker download_worker inpaint_lama_bin pgrust_worker upload_worker worker_supervisor'.split():
 b=read(a.bin,name);need(b.startswith(b'\x7fELF\x02\x01') and b[18:20]==b'\x3e\x00' and len(b)>65536,'Invalid Linux binary '+name);l['pgrust_v3/bin/'+name]=b
for f in a.dist.rglob('*'):
 if f.is_dir():continue
 n=f.relative_to(a.dist).as_posix();need(re.fullmatch(r'index\.html|assets/[\w.-]+\.(js|css)|fonts/[\w.-]+\.woff2',n),'Unexpected UI asset '+n);l['fontend_v3/dist/'+n]=read(a.dist,n)
idx=l['fontend_v3/dist/index.html'];need(b'.js' in idx,'Missing UI entry')
for ref in re.findall(rb'(?:src|href)="[./]*(assets/[^"?]+)',idx):need('fontend_v3/dist/'+ref.decode() in l,'Missing UI asset')
d={n:read(a.docs,n).replace(b'\r\n',b'\n') for n in ('README.md','RELEASE_NOTES.md','VALIDATION.md')}
need(all(v.encode() in b for b in d.values()),'Each document must identify '+v)
d['release-metadata.json']=js(dict(version=v,platform='linux-x86_64',base_commit=git('rev-parse','HEAD'),working_tree=bool((new|changed)&set(s)),created_utc=datetime.datetime.fromtimestamp(a.epoch,datetime.timezone.utc).isoformat(),schema=max(int(n.split('/')[-1][:4]) for n in l if n.startswith('pgrust_v3/migrations/')),engine='PgRust 0.4-beta 20911cc',rust=a.rust,lama='External model and ONNX Runtime. Optional fused CUDA dependencies external.',validation='See VALIDATION.md'))
s.update(d);l.update(d);d['source-files.json']=js({n:sha(b) for n,b in s.items()});s.update(d)
out.mkdir()
for n,b in d.items():(out/n).write_bytes(b)
for kind,files in [('source',s),('linux',l)]:
 path=out/f'autoreup-{v}-{kind}.tar.gz'
 with path.open('xb') as raw,gzip.GzipFile(filename='',mode='wb',fileobj=raw,mtime=a.epoch) as gz,tarfile.open(fileobj=gz,mode='w|') as z:
  for n,b in sorted(files.items()):
   m=tarfile.TarInfo(n);m.size=len(b);m.mtime=a.epoch;m.mode=archive_mode(kind,n);z.addfile(m,io.BytesIO(b))
 with tarfile.open(path) as z:
  need(z.getnames()==sorted(files),'Archive layout mismatch')
  for m in z:need(m.mode==archive_mode(kind,m.name) and z.extractfile(m).read()==files[m.name],'Archive mismatch '+m.name)
 print(kind,len(files),path.stat().st_size)
(out/'SHA256.txt').write_bytes(''.join(sha(f.read_bytes())+'  '+f.name+'\n' for f in sorted(out.iterdir(),key=lambda f:f.name)).encode())
print(out)
