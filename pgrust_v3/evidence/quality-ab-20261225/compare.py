from pathlib import Path
import os, subprocess, time, json, hashlib
import numpy as np, cv2, onnxruntime as ort
base=Path(os.environ['TEMP']); src=base/'lama_test'; model=base/'rust_ai_bench/models/lama/lama_fp32.onnx'
exe=base/'quality-telea-isolated-20261225/release/telea_compare.exe'
out=Path(__file__).resolve().parent
sess=ort.InferenceSession(str(model),providers=['CPUExecutionProvider'])
# Context-resize technique from local run_sub2.py. Accept arbitrary binary masks.
def lama(frame,mask):
    H,W=frame.shape[:2]; x,y,w,h=cv2.boundingRect(mask); s=max(w+128,h+128,512)
    a=max(0,min(W-s,x+w//2-s//2)); b=max(0,min(H-s,y+h//2-s//2)); roi=np.s_[b:b+s,a:a+s]
    img=cv2.resize(frame[roi],(512,512),interpolation=cv2.INTER_AREA)
    m=cv2.resize(mask[roi],(512,512),interpolation=cv2.INTER_NEAREST)
    inp=(img[:,:,::-1].astype(np.float32)/255).transpose(2,0,1)[None]
    t=time.perf_counter(); pred=sess.run(None,{'image':inp,'mask':m[None,None].astype(np.float32)/255})[0][0]; dt=time.perf_counter()-t
    if pred.max()<=1.01: pred=pred*255
    up=cv2.resize(pred.transpose(1,2,0)[:,:,::-1].clip(0,255).astype(np.uint8),(s,s),interpolation=cv2.INTER_CUBIC)
    result=frame.copy(); result[roi][mask[roi]>0]=up[mask[roi]>0]; return result,dt
rows=[]
for t,rect in [(5,(576,943,775,74)),(600,(712,955,498,58)),(1050,(618,959,694,62))]:
    original=cv2.imread(str(out/f'sub-{t}'/'input.png')); assert original.shape==(1080,1920,3)
    for ty in ('sub','wide','logo','ref'):
        f=original.copy(); mask=np.zeros(f.shape[:2],np.uint8); key=f'{ty}-{t}'; folder=out/key;folder.mkdir(exist_ok=True)
        if ty=='ref':
            glyph=mask.copy(); cv2.putText(glyph,'XIN CHAO VIET NAM',(601,693),cv2.FONT_HERSHEY_SIMPLEX,2,255,7,cv2.LINE_AA); f[glyph>0]=0;cv2.putText(f,'XIN CHAO VIET NAM',(601,693),cv2.FONT_HERSHEY_SIMPLEX,2,(255,255,255),3,cv2.LINE_AA); mask=cv2.dilate((glyph>0).astype(np.uint8)*255,np.ones((5,5),np.uint8)); x,y,w,h=cv2.boundingRect(mask)
        else:
            x,y,w,h=rect if ty=='sub' else ({5:(549,929,830,117),600:(673,932,570,114),1050:(592,930,746,110)}[t] if ty=='wide' else (1434,15,483,103)); mask[y:y+h,x:x+w]=255
        def save(name,img): assert cv2.imwrite(str(folder/(name+'.png')),img)
        save('input',f);save('mask',mask)
        a=time.perf_counter();subprocess.run([str(exe),'telea','input.png','mask.png','telea.png'],cwd=folder,check=True);td=time.perf_counter()-a
        tel=cv2.imread(str(folder/'telea.png')); a=time.perf_counter();la,ld=lama(cv2.imread(str(folder/'input.png')),cv2.imread(str(folder/'mask.png'),0));save('lama',la);lt=time.perf_counter()-a;sel=mask>0
        assert np.array_equal(tel[~sel],f[~sel]) and np.array_equal(la[~sel],f[~sel]); r={'id':key,'mask_pixels':int(sel.sum()),'telea_cli_s':round(td,3),'lama_inference_s':round(ld,3),'lama_total_s':round(lt,3)}
        crop=np.s_[max(0,y-55):y+h+55,max(0,x-70):x+w+70]; stack=[]
        for label,img in [('Input',f),('Telea Rust',tel),('LaMa ONNX',la)]+([('Reference',original)] if ty=='ref' else []):
            if ty=='ref' and label in ('Telea Rust','LaMa ONNX'):
                diff=img[sel].astype(float)-original[sel]; r[label]={'MAE':round(abs(diff).mean(),3),'PSNR':round(10*np.log10(255**2/(diff**2).mean()),3)}
            c=img[crop]; tile=cv2.copyMakeBorder(c,32,0,0,0,cv2.BORDER_CONSTANT,value=(30,25,20));cv2.putText(tile,f'{key}  /  {label}',(10,22),cv2.FONT_HERSHEY_SIMPLEX,.56,(255,255,255),1,cv2.LINE_AA);stack.append(tile)
        save('comparison',np.vstack(stack)); rows.append(r);print(r,flush=True);(out/'metrics.json').write_text(json.dumps(rows,indent=2))
print(hashlib.sha256(model.read_bytes()).hexdigest())
