import json,os,cv2,shutil,numpy as np,statistics
from pathlib import Path
base=Path(os.environ['TEMP'])/'quality-lama-20261225'; names='wide-600 wide-5 logo-1050 sub-600 ref-5 ref-600 ref-1050 sub-5 sub-1050 logo-5 logo-600 wide-1050'.split()
logs=[json.loads(z) for z in (base/'rust.log').read_text().splitlines()];assert len(logs)==len(names)
for name,r in zip(names,logs):
    d=Path(name);shutil.copyfile(base/(name+'.png'),d/'rust.png');r['id']=name
    src=cv2.imread(str(d/'input.png'));m=cv2.imread(str(d/'mask.png'),0);f=cv2.imread(str(d/'rust.png'));assert np.array_equal(f[m==0],src[m==0]);x,y,w,h=cv2.boundingRect(m);r['outside_changed']=0
    a=r['roi'];assert a['x0']<=x and a['y0']<=y and a['x0']+a['width']>=x+w and a['y0']+a['height']>=y+h
    if name.startswith('ref'):
        gt=cv2.imread('sub-'+name.split('-')[1]+'/input.png');diff=f[m>0].astype(float)-gt[m>0];r['MAE']=round(abs(diff).mean(),3);r['PSNR']=round(10*np.log10(255**2/(diff**2).mean()),3);print(name,r['MAE'],r['PSNR'])
    stack=cv2.imread(str(d/'comparison.png'));tile=cv2.copyMakeBorder(f[max(0,y-55):y+h+55,max(0,x-70):x+w+70],32,0,0,0,cv2.BORDER_CONSTANT,value=(30,25,20));cv2.putText(tile,name+'  /  LaMa Rust 0.1.35',(10,22),cv2.FONT_HERSHEY_SIMPLEX,.56,(255,255,255),1,cv2.LINE_AA);cut=len(tile)*3;cv2.imwrite(str(d/'native.png'),np.vstack([stack[:cut],tile,stack[cut:]]))
print('means',*[statistics.mean(r[k] for r in logs if k in r) for k in ['MAE','PSNR']],statistics.median(r['infer_ms'] for r in logs));Path('native.json').write_text(json.dumps(logs,indent=2));assert np.array_equal(cv2.imread(str(base/'default.png')),cv2.imread('wide-5/rust.png'));assert np.array_equal(cv2.imread(str(base/'small.png')),cv2.imread(str(base/'empty-out.png')));print('PASS')
