"""Package CI-built native launchers as verified assets for code-only updates."""
from pathlib import Path
import base64
import ast
import ctypes
from ctypes import wintypes
import hashlib
import io
import json
import lzma
import shutil
import struct
import subprocess
import sys
import textwrap
import zipfile

root = Path(__file__).resolve().parents[1]
output = Path(sys.argv[1]).resolve()
base = output / 'Farol.exe'
api = ctypes.WinDLL('kernel32', use_last_error=True)
api.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR,wintypes.BOOL]
api.BeginUpdateResourceW.restype = wintypes.HANDLE
api.UpdateResourceW.argtypes = [wintypes.HANDLE,ctypes.c_void_p,ctypes.c_void_p,wintypes.WORD,ctypes.c_void_p,wintypes.DWORD]
api.UpdateResourceW.restype = wintypes.BOOL
api.EndUpdateResourceW.argtypes = [wintypes.HANDLE,wintypes.BOOL]
api.EndUpdateResourceW.restype = wintypes.BOOL
assets = {'auto':base.read_bytes()}
recognized=set()
previous=root/'launcher_assets.py'
if previous.exists():
    for node in ast.parse(previous.read_text(encoding='utf-8')).body:
        if isinstance(node,ast.Assign):
            names={target.id for target in node.targets if isinstance(target,ast.Name)}
            if names.intersection({'HASHES','RECOGNIZED_HASHES'}):
                value=ast.literal_eval(node.value)
                recognized.update(value.values() if isinstance(value,dict) else value)
for name, mode in (('Farol',1),('Darwin',2),('flat',3)):
    target = output / ('layout-'+name+'.exe')
    shutil.copyfile(base,target)
    handle = api.BeginUpdateResourceW(str(target),False)
    if not handle: raise ctypes.WinError(ctypes.get_last_error())
    value = wintypes.DWORD(mode)
    success = api.UpdateResourceW(handle,ctypes.c_void_p(10),ctypes.c_void_p(201),0,ctypes.byref(value),4)
    if not success:
        api.EndUpdateResourceW(handle,True)
        raise ctypes.WinError(ctypes.get_last_error())
    if not api.EndUpdateResourceW(handle,False): raise ctypes.WinError(ctypes.get_last_error())
    assets[name] = target.read_bytes()
hashes = {name:hashlib.sha256(data).hexdigest() for name,data in assets.items()}
recognized.update(hashes.values())
assert all(len(digest)==64 and all(c in '0123456789abcdef' for c in digest) for digest in recognized)
assert all(0<len(data)<2*1024*1024 for data in assets.values())
for data in assets.values():
    pe=struct.unpack_from('<I',data,0x3c)[0]
    assert data[pe:pe+4]==b'PE\0\0' and struct.unpack_from('<H',data,pe+24+68)[0]==2
stream = io.BytesIO()
with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED) as archive:
    for name,data in sorted(assets.items()):
        info=zipfile.ZipInfo(name+'.exe',date_time=(1980,1,1,0,0,0))
        archive.writestr(info,data)
encoded=base64.b64encode(lzma.compress(stream.getvalue(),preset=6)).decode('ascii')
module='''"""CI-built Windows GUI entry points; no script host or console required."""
import base64
import hashlib
import io
import lzma
import zipfile

'''
module+='HASHES = '+repr(hashes)+'\nRECOGNIZED_HASHES = '+repr(tuple(sorted(recognized)))+'\n\n_BUNDLE = (\n'+''.join('    '+repr(line)+'\n' for line in textwrap.wrap(encoded,100))+')\n'
module+='''
def launcher_bytes(layout):
    expected=HASHES[layout]
    with zipfile.ZipFile(io.BytesIO(lzma.decompress(base64.b64decode(_BUNDLE)))) as archive:
        data=archive.read(layout+'.exe')
    if hashlib.sha256(data).hexdigest()!=expected:
        raise ValueError('El acceso de Farol no supera su comprobación de integridad.')
    return data
'''
(root/'launcher_assets.py').write_text(module,encoding='utf-8',newline='\n')
shutil.copyfile(base,root/'Farol.exe')
head=subprocess.run(['git','rev-parse','HEAD'],cwd=root,check=True,capture_output=True,text=True).stdout.strip()
metadata={'source_commit':head,'version':(root/'VERSION.txt').read_text().splitlines()[0],'sha256':hashes,'size':{name:len(data) for name,data in assets.items()}}
(output/'provenance.json').write_text(json.dumps(metadata,indent=2)+'\n',encoding='utf-8')
shutil.copyfile(root/'launcher_assets.py',output/'launcher_assets.py')
print(json.dumps(metadata,indent=2))
