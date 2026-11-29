import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const run=(command,args)=>spawnSync(command,args,{encoding:'utf8',cwd:root});
const hasPyModule=mod=>run('python3',['-c',`import ${mod}`]).status===0;
const pillowAvailable=hasPyModule('PIL');
const fontToolsAvailable=hasPyModule('fontTools');

test('init_project copies .aixignore packaging hygiene rules',()=>{
  const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'aiui-aixignore-'));
  try{
    const dest=path.join(tmp,'demo');
    const res=run('python3',['scripts/init_project.py',dest,'--name','Demo Scene']);
    assert.equal(res.status,0,res.stderr);
    const ignoreFile=path.join(dest,'.aixignore');
    assert(fs.existsSync(ignoreFile),'Expected starter .aixignore to be copied');
    const rules=fs.readFileSync(ignoreFile,'utf8').split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
    for(const rule of ['.DS_Store','Thumbs.db','*.bak','*.backup*','*.tmp','*.log','node_modules/','.git/']){
      assert(rules.includes(rule),`Missing .aixignore rule: ${rule}`);
    }
  }finally{fs.rmSync(tmp,{recursive:true,force:true});}
});

test('optimize_assets.py and subset_font.py expose CLI help cleanly',()=>{
  const a=run('python3',['scripts/optimize_assets.py','--help']);
  if(pillowAvailable){assert.equal(a.status,0,a.stderr);assert.match(a.stdout,/opaque-jpeg/);assert.match(a.stdout,/alpha-png8/);assert.match(a.stdout,/lossless-png/);}
  const b=run('python3',['scripts/subset_font.py','--help']);
  if(fontToolsAvailable){assert.equal(b.status,0,b.stderr);assert.match(b.stdout,/--source-dir/);}
});

test('optimize_assets.py opaque-jpeg flattens A=254 noise to progressive/baseline JPEG and enforces PSNR gate',{skip:!pillowAvailable},()=>{
  const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'aiui-opt-jpg-'));
  try{
    const srcPng=path.join(tmp,'pano.png');
    const transPng=path.join(tmp,'trans.png');
    const gen=run('python3',['-c',`
from PIL import Image
w, h = 256, 128
im = Image.new('RGBA', (w, h))
px = im.load()
for y in range(h):
    for x in range(w):
        g = int((x * 180 / w + y * 50 / h) % 220)
        a = 254 if (x + y) % 19 == 0 else 255
        px[x, y] = (round(g * 0.25), g, round(g * 0.37), a)
im.save(${JSON.stringify(srcPng)})
px[0, 0] = (0, 0, 0, 0)
im.save(${JSON.stringify(transPng)})
`]);
    assert.equal(gen.status,0,gen.stderr);

    // Progressive SOF2 JPEG
    const outProg=path.join(tmp,'pano-prog.jpg');
    const reportPath=path.join(tmp,'report.json');
    const r1=run('python3',['scripts/optimize_assets.py','opaque-jpeg','--input',srcPng,'--output',outProg,'--quality','87','--min-psnr','42','--report',reportPath]);
    assert.equal(r1.status,0,r1.stderr);
    const summary=JSON.parse(r1.stdout);
    assert.equal(summary.passed,true);
    assert(summary.minGPsnrDb>=42,`Expected G-PSNR >= 42, got ${summary.minGPsnrDb}`);
    const jpgProg=fs.readFileSync(outProg);
    assert(jpgProg[0]===0xff&&jpgProg[1]===0xd8&&jpgProg[2]===0xff,'Expected JPEG magic');
    assert(jpgProg.includes(Buffer.from([0xff,0xc2])),'Expected progressive SOF2 marker');
    assert(fs.existsSync(reportPath));

    // Baseline SOF0 JPEG
    const outBase=path.join(tmp,'pano-base.jpg');
    const r2=run('python3',['scripts/optimize_assets.py','opaque-jpeg','--input',srcPng,'--output',outBase,'--baseline','--quality','87']);
    assert.equal(r2.status,0,r2.stderr);
    const jpgBase=fs.readFileSync(outBase);
    assert(jpgBase.includes(Buffer.from([0xff,0xc0])),'Expected baseline SOF0 marker');

    // Transparent image rejected without --force-opaque
    const rTrans=run('python3',['scripts/optimize_assets.py','opaque-jpeg','--input',transPng,'--output',path.join(tmp,'bad.jpg')]);
    assert.notEqual(rTrans.status,0,'Transparent image should be rejected by opaque-jpeg');

    // Impossible PSNR gate fails non-zero
    const rGate=run('python3',['scripts/optimize_assets.py','opaque-jpeg','--input',srcPng,'--output',path.join(tmp,'gate.jpg'),'--min-psnr','99']);
    assert.notEqual(rGate.status,0,'Unmet --min-psnr gate must exit non-zero');
  }finally{fs.rmSync(tmp,{recursive:true,force:true});}
});

test('optimize_assets.py alpha-png8 zeroes A=0 RGB, emits PNG-8+tRNS with 0 alpha diffs, and lossless-png stays bit-exact',{skip:!pillowAvailable},()=>{
  const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'aiui-opt-png8-'));
  try{
    const spritePng=path.join(tmp,'sprite.png');
    const gen=run('python3',['-c',`
from PIL import Image
w, h = 128, 128
im = Image.new('RGBA', (w, h))
px = im.load()
for y in range(h):
    for x in range(w):
        dx, dy = x - 64, y - 64
        d = (dx*dx + dy*dy) ** 0.5
        if d > 52:
            # Deliberately dirty hidden RGB under A=0
            px[x, y] = ((x * 7) % 256, (y * 11) % 256, ((x + y) * 5) % 256, 0)
        elif d > 44:
            step = int((52 - d) / 8.0 * 8)
            a = max(16, min(240, step * 32))
            g = 60 + (x + y) % 140
            px[x, y] = (round(g * 0.25), g, round(g * 0.37), a)
        else:
            g = 20 + int((x * 1.4 + y * 0.7)) % 210
            px[x, y] = (round(g * 0.25), g, round(g * 0.37), 255)
im.save(${JSON.stringify(spritePng)})
`]);
    assert.equal(gen.status,0,gen.stderr);

    // Monochrome-green exact-alpha PNG-8
    const outMono=path.join(tmp,'sprite-mono.png');
    const rMono=run('python3',['scripts/optimize_assets.py','alpha-png8','--input',spritePng,'--output',outMono,'--monochrome-green','--require-exact-alpha','--min-psnr','40']);
    assert.equal(rMono.status,0,rMono.stderr);
    const monoSummary=JSON.parse(rMono.stdout);
    assert.equal(monoSummary.passed,true);
    assert.equal(monoSummary.totalAlphaDiffPixels,0);
    assert(monoSummary.minVisibleGPsnrDb>=40);
    assert(monoSummary.afterBytes<monoSummary.beforeBytes,'Expected PNG-8 to shrink sprite');
    const monoBuf=fs.readFileSync(outMono);
    assert.equal(monoBuf[25],3,'Expected PNG color type 3 (indexed PNG-8)');

    // Verify zeroed hidden RGB under A=0
    const checkZero=run('python3',['-c',`
from PIL import Image
im = Image.open(${JSON.stringify(outMono)})
assert im.mode == 'P', im.mode
rgba = im.convert('RGBA').tobytes()
for i in range(0, len(rgba), 4):
    if rgba[i+3] == 0:
        assert rgba[i] == 0 and rgba[i+1] == 0 and rgba[i+2] == 0, 'Nonzero RGB under A=0'
`]);
    assert.equal(checkZero.status,0,checkZero.stderr);

    // General RGBA PNG-8 fallback
    const outGen=path.join(tmp,'sprite-gen.png');
    const rGen=run('python3',['scripts/optimize_assets.py','alpha-png8','--input',spritePng,'--output',outGen,'--general-rgba','--colors','128']);
    assert.equal(rGen.status,0,rGen.stderr);
    assert.equal(fs.readFileSync(outGen)[25],3);

    // Lossless PNG cleanup
    const outLL=path.join(tmp,'sprite-lossless.png');
    const rLL=run('python3',['scripts/optimize_assets.py','lossless-png','--input',spritePng,'--output',outLL]);
    assert.equal(rLL.status,0,rLL.stderr);
    const llSummary=JSON.parse(rLL.stdout);
    assert.equal(llSummary.passed,true);
    assert.equal(llSummary.totalAlphaDiffPixels,0);
    assert.equal(llSummary.allVisibleRgbaExact,true);
    assert(llSummary.afterBytes<llSummary.beforeBytes,'Zeroing dirty A=0 RGB should shrink lossless PNG');
  }finally{fs.rmSync(tmp,{recursive:true,force:true});}
});

test('subset_font.py trims OTF pixel font cleanly with zero dropped glyphs',{skip:!fontToolsAvailable},()=>{
  const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'aiui-subset-font-'));
  try{
    const srcDir=path.join(tmp,'src');
    fs.mkdirSync(srcDir,{recursive:true});
    fs.writeFileSync(path.join(srcDir,'scene.js'),'export const LABEL="空間場景 · 菜單切換 · 音量 80% ▶";\n');
    fs.writeFileSync(path.join(srcDir,'page.ink'),'<script setup>const tip="低頭編輯，長按菜單";</script>\n');
    const srcFont=path.join(root,'assets/fonts/FusionPixel12Traditional.otf');
    const outFont=path.join(tmp,'FusionPixel12.subset.otf');
    const charsetOut=path.join(tmp,'charset.txt');
    const reportOut=path.join(tmp,'subset-report.json');
    const res=run('python3',[
      'scripts/subset_font.py',
      '--font',srcFont,
      '--output',outFont,
      '--source-dir',srcDir,
      '--write-charset',charsetOut,
      '--report',reportOut
    ]);
    assert.equal(res.status,0,res.stderr);
    const summary=JSON.parse(res.stdout);
    assert.equal(summary.passed,true);
    assert.equal(summary.droppedCodepoints,0);
    assert(summary.unpackedBytesAfter<summary.unpackedBytesBefore*0.15,'Expected >85% unpacked OTF reduction');
    assert(summary.zipDeflatedBytesAfter<summary.zipDeflatedBytesBefore*0.15,'Expected >85% zip-deflated OTF reduction');
    assert(fs.readFileSync(outFont).subarray(0,4).equals(Buffer.from('OTTO')),'Expected valid OTF header');
    assert(fs.existsSync(charsetOut));
    assert(fs.existsSync(reportOut));
    // Verify overwriting source without --in-place is refused
    const refused=run('python3',['scripts/subset_font.py','--font',outFont,'--output',outFont,'--source-dir',srcDir]);
    assert.notEqual(refused.status,0,'Must refuse overwriting --font without --in-place');
  }finally{fs.rmSync(tmp,{recursive:true,force:true});}
});
