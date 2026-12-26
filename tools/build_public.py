"""Build only the public portable ZIP. Run with bundled python.exe."""
from pathlib import Path
import sys, tempfile, shutil, json, zipfile
from datetime import datetime, timezone
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
import build_standalone as pkg
import build_launcher_exe as launcher

VERSION='0.2.0a3'
PUBLIC=ROOT/'tools/public'
OUT=ROOT/'release'/('public-v'+VERSION)

def build(tmp):
    stage=tmp/'MuvStudio'
    stage.mkdir()
    py=stage/'python'
    ignore=shutil.ignore_patterns('__pycache__','*.pyc','*.pyo','*.pdb','sitecustomize.py','app_icon.ico')
    shutil.copytree(ROOT/'python',py,ignore=ignore)
    source=tmp/'src/standalone'
    shutil.copytree(ROOT/'src/standalone',source,ignore=ignore)
    web=source/'studio/web'
    for f in [source/'studio/app.py',web/'index.html',web/'i18n.js']:
        f.write_text(f.read_text(encoding='utf8').replace('Muv-Luv Studio','MuvStudio').replace('Muv-Luv Monitor','MuvStudio Monitor'),encoding='utf8')
    js=web/'app.js'
    hook='    loadPresetByKey(boot.default_preset || "launch_replay");'
    s=js.read_text(encoding='utf8')
    assert s.count(hook)==1
    js.write_text(s.replace(hook,hook+'\n'+(PUBLIC/'announcement.js').read_text(encoding='utf8')),encoding='utf8')
    with (web/'styles.css').open('a',encoding='utf8') as css:
        css.write('\n'+(PUBLIC/'announcement.css').read_text(encoding='utf8'))
    ico=web/'app_icon.ico'
    shutil.copy2(ROOT/"resource/ui/app_icon.ico",ico)
    launcher.CS_SOURCE=launcher.CS_SOURCE.replace('Muv-Luv Studio','MuvStudio').replace('0.2.0.0','0.2.0.3')
    launcher.build_launcher(stage/'MuvStudio.exe',ico)
    pkg.REPO_ROOT=tmp
    try:
        wheel=pkg._build_pure_wheel(tmp,VERSION)
    finally:
        pkg.REPO_ROOT=ROOT
    pkg._install_wheel_into_python(py,wheel)
    ocr=pkg._verify_ocr_assets(ROOT/'resource')
    dest=stage/'resource/model/ocr'
    dest.mkdir(parents=True)
    for name in pkg.EXPECTED_OCR_SHA256:
        shutil.copy2(ROOT/'resource/model/ocr'/name,dest/name)
    pkg._write_launchers(stage)
    pkg._write_readme(stage,VERSION)
    for name in ('LICENSE','LICENSE-PaddleOCR.txt','requirements-standalone-py312.lock.txt'):
        shutil.copy2(ROOT/name,stage/name)
    shutil.copy2(PUBLIC/'THIRD_PARTY.md',stage)
    notices=stage/'notices'
    notices.mkdir()
    for f in PUBLIC.glob('*.txt'):
        shutil.copy2(f,notices/f.name)
    mit=(ROOT/'LICENSE').read_text(encoding='utf8').split('Permission is hereby granted',1)[1]
    (notices/'proxy_tools-MIT.txt').write_text('proxy_tools 0.1.0 / MIT\nCopyright (c) 2013 by Armin Ronacher (adapted by Jonathan Tushman 2014).\n\nPermission is hereby granted'+mit,encoding='utf8')
    sp=py/'Lib/site-packages'
    lines=[]
    for info in sorted(sp.glob('*.dist-info')):
        files=[p.relative_to(sp).as_posix() for p in info.rglob('*') if p.is_file() and any(t in p.name.lower() for t in ('license','licence','copying','notice'))]
        lines.append(info.stem+'\n  '+'\n  '.join(files or ['See THIRD_PARTY.md and LICENSE']))
    (notices/'components.txt').write_text('\n'.join(lines),encoding='utf8')
    (stage/'更新公告.txt').write_text(f'''MuvStudio v{VERSION}  |  Windows x64
完整解压到新文件夹后双击 MuvStudio.exe。请勿覆盖旧目录，以免混入旧版素材。
实跑期间持续监看，按原始 720p 显示。脚本取帧与预览帧率独立。
延长冷启动等待。更新强化入口和任务奖励判断。每日补做默认关闭，仅在确认未完成时执行。
本版保留原图标，未附游戏图像模板和角色头像。部分导航、战斗、采掘及约会识别可能受限。
请先使用观察模式检查设备和画面。启动步骤见 README-standalone.md。点击底部版本号可重看公告。
非官方独立工具。第三方权利声明见 THIRD_PARTY.md。''',encoding='utf-8-sig')
    (stage/'manifest.json').write_text(json.dumps(dict(product='MuvStudio',version=VERSION,edition='public',built_at_utc=datetime.now(timezone.utc).isoformat(),ocr_assets=ocr,game_images=False),indent=2),encoding='utf8')
    z=tmp/f'MuvStudio-v{VERSION}-win-x64.zip'
    pkg._zip_directory(stage,z,arc_prefix='MuvStudio/')
    violations=pkg._audit_zip(z,[],check_text_paths=False)
    with zipfile.ZipFile(z) as zipf:
        assert zipf.testzip() is None
        for n in zipf.namelist():
            low=n.lower()
            if any(x in low for x in ('/date_avatars/','/resource/image/','/screen/','/profiles/','/settings.json','/logs/')) or low.endswith(('.sqlite3','.db','.png','.jpg','.jpeg','.webp','.gif','.log','.pem.key')):
                violations.append(n)
            if low.endswith('.ico') and zipf.read(n)!=ico.read_bytes():
                violations.append(n)
            if low.endswith(('.py','.json','.js','.html','.css','.md','.txt','.bat','.pth')):
                raw=zipf.read(n).lower()
                for path in (ROOT,Path.home()):
                    if any(k.lower().encode() in raw for k in (str(path),path.as_posix(),str(path).replace('\\','\\\\'))):
                        violations.append(n)
    if violations: raise ValueError(violations)
    provenance=pkg._collect_git_provenance(ROOT)
    build_id=str(provenance['build_id'])
    built_at=datetime.now(timezone.utc).isoformat()
    sha=pkg._sha256_file(z)
    report={
        'product':'MuvStudio',
        'channel':'public',
        'version':VERSION,
        'built_at_utc':built_at,
        'archive':z.name,
        'sha256':sha,
        'size':z.stat().st_size,
        'ocr_assets':ocr,
        'game_images':False,
        **provenance,
    }
    report_name=f'build-report-{build_id}.json'
    sums_text=f'{sha}  {z.name}\n'
    report_text=json.dumps(report,ensure_ascii=False,indent=2)
    immutable_dir=OUT/'builds'/build_id
    immutable_dir.mkdir(parents=True,exist_ok=True)
    pkg._atomic_copy_file(z,immutable_dir/z.name)
    if pkg._sha256_file(immutable_dir/z.name)!=sha:
        raise RuntimeError('Immutable public build archive SHA-256 verification failed')
    (immutable_dir/'SHA256SUMS.txt').write_text(sums_text,encoding='utf8')
    (immutable_dir/report_name).write_text(report_text,encoding='utf8')
    OUT.mkdir(parents=True,exist_ok=True)
    pkg._atomic_copy_file(z,OUT/z.name)
    sums_tmp=OUT/'.SHA256SUMS.txt.tmp'
    sums_tmp.write_text(sums_text,encoding='utf8')
    import os
    os.replace(sums_tmp,OUT/'SHA256SUMS.txt')
    rep_tmp=OUT/f'.{report_name}.tmp'
    rep_tmp.write_text(report_text,encoding='utf8')
    os.replace(rep_tmp,OUT/report_name)
    print(OUT/z.name,sha,build_id)

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as td:
        build(Path(td))
