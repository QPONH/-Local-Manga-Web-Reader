#!/usr/bin/env python3
"""局域网漫画阅读器 + Local Asset Search by Tag 兼容标签入口。

只使用 Python 标准库。默认数据库路径与桌面项目一致：
%LOCALAPPDATA%/LocalAssetSearch/assets.db

漫画文件夹按规范化绝对路径映射到 Assets.Path；若桌面索引已经存在该
folder Asset 就直接复用，否则首次保存标签时才创建一条兼容的 folder Asset。
"""

import argparse
import html
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
APP_DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "LocalAssetSearch"


def sort_key(name):
    return [int(x) if x.isdigit() else x.casefold() for x in re.split(r"(\d+)", name)]


def default_db_path():
    return APP_DATA / "assets.db"


def canonical(path):
    return str(Path(path).expanduser().resolve())


class TagStore:
    """A small Python adapter using the existing SQLite schema and SQL semantics."""

    def __init__(self, db_path):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_done = False
        self._init_or_validate()

    def connect(self):
        c = sqlite3.connect(str(self.path), timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def _init_or_validate(self):
        c = self.connect()
        try:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                c.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS Roots(Id INTEGER PRIMARY KEY, Path TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS Assets(
                  Id INTEGER PRIMARY KEY, Path TEXT NOT NULL UNIQUE, ParentPath TEXT NOT NULL,
                  Name TEXT NOT NULL, Kind TEXT NOT NULL CHECK(Kind IN ('folder','image')),
                  Size INTEGER NOT NULL DEFAULT 0, ModifiedUtc TEXT NOT NULL,
                  ExistsNow INTEGER NOT NULL DEFAULT 1, FavPage INTEGER, FavPos INTEGER,
                  SortTitle TEXT, WorkId TEXT, Authors TEXT, GlobalIndex INTEGER);
                CREATE INDEX IF NOT EXISTS IX_Assets_ParentPath ON Assets(ParentPath);
                CREATE INDEX IF NOT EXISTS IX_Assets_Name ON Assets(Name);
                CREATE TABLE IF NOT EXISTS Tags(
                  Id INTEGER PRIMARY KEY, Name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                  Color TEXT NOT NULL DEFAULT '#64748b', Category TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS Categories(
                  Id INTEGER PRIMARY KEY, Name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                  SortOrder INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS AssetTags(
                  AssetId INTEGER NOT NULL REFERENCES Assets(Id) ON DELETE CASCADE,
                  TagId INTEGER NOT NULL REFERENCES Tags(Id) ON DELETE CASCADE,
                  PRIMARY KEY(AssetId,TagId));
                CREATE TABLE IF NOT EXISTS Groups(Id INTEGER PRIMARY KEY, Name TEXT NOT NULL UNIQUE COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS GroupAssets(
                  GroupId INTEGER NOT NULL REFERENCES Groups(Id) ON DELETE CASCADE,
                  AssetId INTEGER NOT NULL REFERENCES Assets(Id) ON DELETE CASCADE,
                  PRIMARY KEY(GroupId,AssetId));
                CREATE TABLE IF NOT EXISTS HiddenPaths(Path TEXT NOT NULL PRIMARY KEY);
                """)
            else:
                required = {"Assets", "Tags", "AssetTags"}
                missing = required - tables
                if missing:
                    raise RuntimeError("数据库缺少兼容表：" + ", ".join(sorted(missing)))
                tag_columns = {r[1] for r in c.execute("PRAGMA table_info(Tags)")}
                needs_migration = "Category" not in tag_columns or "Categories" not in tables
                if needs_migration:
                    self._backup_before_write()
                    if "Category" not in tag_columns:
                        c.execute("ALTER TABLE Tags ADD COLUMN Category TEXT NOT NULL DEFAULT ''")
                    if "Categories" not in tables:
                        c.execute("CREATE TABLE IF NOT EXISTS Categories(Id INTEGER PRIMARY KEY, Name TEXT NOT NULL UNIQUE COLLATE NOCASE, SortOrder INTEGER NOT NULL DEFAULT 0)")
                    c.commit()
        finally:
            c.close()

    def _backup_before_write(self):
        if self._backup_done or not self.path.exists():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.path.with_name(f"{self.path.stem}.before-manga-web-{stamp}.bak")
        if target.exists():
            return target
        source = self.connect()
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close(); source.close()
        self._backup_done = True
        return target

    def list_tags(self):
        c = self.connect()
        try:
            rows = c.execute("""SELECT t.Id,t.Name,t.Category,
              (SELECT COUNT(*) FROM AssetTags at WHERE at.TagId=t.Id) AS UsageCount
              FROM Tags t LEFT JOIN Categories c ON c.Name=TRIM(t.Category) COLLATE NOCASE
              ORDER BY CASE WHEN TRIM(t.Category)='' THEN 1 ELSE 0 END,
              COALESCE(c.SortOrder,0), t.Category COLLATE NOCASE, t.Name COLLATE NOCASE""").fetchall()
            return [{"id":r["Id"],"name":r["Name"],"category":r["Category"],"usageCount":r["UsageCount"]} for r in rows]
        finally: c.close()

    def tags_for_path(self, path):
        c = self.connect()
        try:
            row = c.execute("SELECT Id FROM Assets WHERE Path=? COLLATE NOCASE LIMIT 1", (canonical(path),)).fetchone()
            if not row: return None, []
            tags = c.execute("SELECT t.Id,t.Name,t.Category FROM AssetTags at JOIN Tags t ON t.Id=at.TagId WHERE at.AssetId=? ORDER BY t.Name COLLATE NOCASE", (row[0],)).fetchall()
            return row[0], [{"id":t["Id"],"name":t["Name"],"category":t["Category"]} for t in tags]
        finally: c.close()

    def ensure_folder(self, path):
        path = canonical(path)
        c = self.connect()
        try:
            row = c.execute("SELECT Id FROM Assets WHERE Path=? COLLATE NOCASE LIMIT 1", (path,)).fetchone()
            if row: return row[0]
            self._backup_before_write()
            parent = str(Path(path).parent); name = Path(path).name
            modified = datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc).isoformat()
            c.execute("""INSERT OR IGNORE INTO Assets(Path,ParentPath,Name,Kind,Size,ModifiedUtc,ExistsNow)
                       VALUES(?,?,?,?,?,?,1)""", (path, parent, name, "folder", 0, modified))
            row = c.execute("SELECT Id FROM Assets WHERE Path=? COLLATE NOCASE LIMIT 1", (path,)).fetchone()
            c.commit()
            return row[0]
        finally: c.close()

    def create_tag(self, name, category=""):
        name = str(name or "").strip()
        if not name or len(name) > 200: raise ValueError("标签名不能为空且不能超过 200 个字符")
        if name == "未分类": raise ValueError("「未分类」是保留名称")
        self._backup_before_write()
        c = self.connect()
        try:
            c.execute("INSERT OR IGNORE INTO Tags(Name,Category) VALUES(?,?)", (name, str(category or "").strip()))
            row = c.execute("SELECT Id,Name,Category FROM Tags WHERE Name=? COLLATE NOCASE", (name,)).fetchone()
            c.commit(); return {"id":row["Id"],"name":row["Name"],"category":row["Category"]}
        finally: c.close()

    def set_tags(self, path, tag_ids):
        asset_id = self.ensure_folder(path)
        ids = sorted({int(x) for x in tag_ids})
        self._backup_before_write()
        c = self.connect()
        try:
            q = ','.join('?' for _ in ids)
            existing = {r[0] for r in c.execute(f"SELECT Id FROM Tags WHERE Id IN ({q})", ids).fetchall()} if ids else set()
            if existing != set(ids): raise ValueError("包含不存在的标签")
            c.execute("DELETE FROM AssetTags WHERE AssetId=?", (asset_id,))
            c.executemany("INSERT OR IGNORE INTO AssetTags(AssetId,TagId) VALUES(?,?)", [(asset_id, i) for i in ids])
            c.commit()
        finally: c.close()
        return self.tags_for_path(path)

    def tag_map_for_paths(self, paths):
        if not paths: return {}
        normalized = [canonical(p) for p in paths]
        c = self.connect()
        try:
            q = ','.join('?' * len(normalized))
            rows = c.execute(f"SELECT a.Path,t.Id,t.Name,t.Category FROM Assets a JOIN AssetTags at ON at.AssetId=a.Id JOIN Tags t ON t.Id=at.TagId WHERE a.Path COLLATE NOCASE IN ({q})", normalized).fetchall()
            result = {}
            for r in rows: result.setdefault(r[0].casefold(), []).append({"id":r[1],"name":r[2],"category":r[3]})
            return result
        finally: c.close()


PAGE = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#171717"><title>本地漫画库</title><style>
:root{color-scheme:dark;--bg:#171717;--panel:#242424;--muted:#aaa;--accent:#e5a34b}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#eee;font:16px system-ui,-apple-system,"Segoe UI",sans-serif}header{position:sticky;top:0;z-index:5;background:#1d1d1df2;backdrop-filter:blur(12px);padding:14px max(16px,env(safe-area-inset-right)) 12px max(16px,env(safe-area-inset-left));border-bottom:1px solid #333}h1{font-size:20px;margin:0 0 10px}.sub{font-size:12px;color:var(--muted)}main{padding:16px;max-width:1100px;margin:auto}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:14px}.card{background:var(--panel);border:1px solid #333;border-radius:12px;overflow:hidden;cursor:pointer;min-width:0}.cover{height:190px;background:#111;display:flex;align-items:center;justify-content:center;color:#888;overflow:hidden}.cover img{width:100%;height:100%;object-fit:cover}.info{padding:10px}.name{font-size:14px;overflow-wrap:anywhere}.count{font-size:12px;color:var(--muted);margin-top:4px}.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.chip,.btn{border:1px solid #555;border-radius:999px;background:#333;color:#fff;padding:7px 10px;cursor:pointer;font:inherit}.chip.on{background:var(--accent);color:#171717;border-color:var(--accent)}.toolbar{display:flex;align-items:center;gap:8px;margin-bottom:12px;flex-wrap:wrap}.btn{border-radius:9px}.btn:active,.card:active{opacity:.75}.hidden{display:none!important}#reader{max-width:900px;margin:auto;padding:0 0 30px}.readerbar{position:sticky;top:0;z-index:4;background:#1d1d1df2;padding:10px 12px;display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}.readerbar .title{font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}.pages img{display:block;width:100%;height:auto;margin:0 auto 2px}.empty{color:var(--muted);text-align:center;padding:50px 10px}dialog{background:#242424;color:#eee;border:1px solid #555;border-radius:14px;max-width:95vw;width:440px}dialog::backdrop{background:#0009}dialog input{width:100%;padding:11px;background:#111;color:#fff;border:1px solid #555;border-radius:9px;margin:8px 0}.tag-group{border-top:1px solid #444;padding:8px 0}.tag-group-title{font-size:12px;color:var(--accent);margin:2px 0 6px}.tagline{display:flex;align-items:center;justify-content:space-between;margin:8px 0}.taglist{max-height:45vh;overflow:auto}.tagrow{display:flex;gap:8px;align-items:center;padding:7px 0}.tagrow input{width:auto;margin:0}.modal-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}@media(min-width:700px){.cover{height:230px}.grid{grid-template-columns:repeat(auto-fill,minmax(180px,1fr))}}
</style></head><body><header id="top"><h1>本地漫画库</h1><input id="search" placeholder="搜索漫画文件夹…" autocomplete="off"><div class="sub" id="status">正在读取目录…</div></header><main id="library"><div class="toolbar"><button class="btn" id="refresh">刷新目录</button><button class="btn" id="tagFilter">标签筛选</button><button class="btn" id="newTag">新建标签</button><select class="btn" id="librarySort"><option value="global">按识别文件 GlobalIndex</option><option value="name">按漫画名称</option></select><span class="sub" id="filterStatus"></span></div><div class="grid" id="grid"></div><div class="empty hidden" id="empty">没有找到漫画文件夹或图片。</div><div class="toolbar" id="libraryPages"><button class="btn" id="prevLibrary">上一页</button><input class="btn" id="libraryPageInput" type="number" min="1" value="1" style="width:76px;text-align:center"><button class="btn" id="jumpLibrary">跳转</button><span class="sub" id="libraryPageStatus"></span><button class="btn" id="nextLibrary">下一页</button></div></main><section id="reader" class="hidden"><div class="readerbar"><button class="btn" id="back">← 目录</button><div class="title" id="readerTitle"></div><button class="btn" id="manage">管理标签</button><button class="btn" id="readMode">翻页</button><button class="btn" id="autoScroll">自动滚动</button><select class="btn" id="scrollSpeed"><option value="20">慢速</option><option value="50" selected>中速</option><option value="100">快速</option><option value="200">极速</option></select><button class="btn" id="topBtn">回顶部</button></div><div class="toolbar" id="pageNav"><button class="btn" id="prevPage">上一页</button><span class="sub" id="pageStatus"></span><button class="btn" id="nextPage">下一页</button></div><div class="pages" id="pages"></div></section><dialog id="tagDialog"><h3>标签筛选</h3><div class="sub">选择多个标签后，可使用 AND（同时拥有）或 OR（任意拥有）。点击分类标题可折叠。</div><div class="toolbar"><button class="chip on" id="modeAny">OR</button><button class="chip" id="modeAll">AND</button><button class="btn" id="clearFilter">清除</button></div><div class="taglist" id="filterTags"></div><div class="modal-actions"><button class="btn" id="closeFilter">完成</button></div></dialog><dialog id="editDialog"><h3 id="editTitle">管理标签</h3><div class="sub">点击分类标题可折叠。</div><div class="taglist" id="editTags"></div><div class="modal-actions"><button class="btn" id="closeEdit">取消</button><button class="btn" id="saveEdit">保存</button></div></dialog><dialog id="newTagDialog"><h3>新建标签</h3><input id="newTagName" placeholder="标签名称"><input id="newTagCategory" placeholder="分类（可选）"><div class="modal-actions"><button class="btn" id="closeNew">取消</button><button class="btn" id="saveNew">创建</button></div></dialog><footer>仅在当前局域网内提供访问 · 请保持电脑运行</footer><script>
const $=s=>document.querySelector(s);let folders=[],tags=[],selected=new Set(),mode='any',editing=null,readerFiles=[],readerIndex=0,readerMode='continuous',libraryPage=1,autoTimer=null,savedBrowseScroll=0;const PAGE_SIZE=40,enc=p=>p.split('/').map(encodeURIComponent).join('/');
async function api(url,opt){const r=await fetch(url,opt);const d=await r.json();if(!r.ok)throw Error(d.error||('HTTP '+r.status));return d}
async function load(){try{[tags,folders]=await Promise.all([api('/api/tags'),api('/api/library?sort='+$('#librarySort').value)]);libraryPage=Math.max(1,Number(localStorage.getItem('las-library-page')||1));savedBrowseScroll=Number(localStorage.getItem('las-browse-scroll')||0);render();$('#status').textContent=`找到 ${folders.length} 个漫画文件夹`;renderFilterTags();requestAnimationFrame(()=>window.scrollTo(0,savedBrowseScroll))}catch(e){$('#status').textContent='读取失败：'+e.message}}
function render(){const q=$('#search').value.trim().toLowerCase(),items=folders.filter(x=>x.name.toLowerCase().includes(q)),pages=Math.max(1,Math.ceil(items.length/PAGE_SIZE));if(libraryPage>pages)libraryPage=pages;localStorage.setItem('las-library-page',libraryPage);const pageItems=items.slice((libraryPage-1)*PAGE_SIZE,libraryPage*PAGE_SIZE);$('#grid').innerHTML='';$('#empty').classList.toggle('hidden',!!items.length);for(const f of pageItems){const c=document.createElement('div');c.className='card';const cv=document.createElement('div');cv.className='cover';if(f.cover){const im=document.createElement('img');im.loading='lazy';im.src='/image/'+enc(f.path)+'/'+encodeURIComponent(f.cover);cv.append(im)}else cv.textContent='暂无封面';const i=document.createElement('div');i.className='info';i.innerHTML=`<div class="name"></div><div class="count">${f.count} 张图片</div><div class="chips"></div>`;i.querySelector('.name').textContent=f.name;for(const t of (f.tags||[])){const s=document.createElement('span');s.className='chip';s.textContent=t.name;i.querySelector('.chips').append(s)}c.append(cv,i);c.onclick=()=>openManga(f);$('#grid').append(c)}$('#libraryPages').classList.toggle('hidden',!items.length);$('#libraryPageStatus').textContent=`第 ${libraryPage} / ${pages} 页 · 共 ${items.length} 本`;$('#libraryPageInput').value=libraryPage;$('#libraryPageInput').max=pages}
function groupedTags(){const groups=new Map();for(const t of tags){const g=t.category?.trim()||'未分类';if(!groups.has(g))groups.set(g,[]);groups.get(g).push(t)}return groups}
function addCollapsibleGroup(box,group,items,makeItem){const section=document.createElement('section');section.className='tag-group';const title=document.createElement('div');title.className='tag-group-title';title.textContent='▾ '+group;const content=document.createElement('div');const key='las-tag-group-'+group;let collapsed=localStorage.getItem(key)==='1';if(collapsed){content.classList.add('hidden');title.textContent='▸ '+group}title.onclick=()=>{collapsed=!collapsed;content.classList.toggle('hidden',collapsed);title.textContent=(collapsed?'▸ ':'▾ ')+group;localStorage.setItem(key,collapsed?'1':'0')};section.append(title,content);for(const t of items)content.append(makeItem(t));box.append(section)}
function renderFilterTags(){const box=$('#filterTags');box.innerHTML='';for(const [group,items] of groupedTags())addCollapsibleGroup(box,group,items,t=>{const b=document.createElement('button');b.className='chip '+(selected.has(t.id)?'on':'');b.textContent=`${t.name} (${t.usageCount})`;b.onclick=()=>{selected.has(t.id)?selected.delete(t.id):selected.add(t.id);renderFilterTags()};return b})}
async function applyFilter(){const ids=[...selected].join(',');folders=await api('/api/library?sort='+$('#librarySort').value+'&tag_ids='+encodeURIComponent(ids)+'&mode='+mode);libraryPage=1;render();$('#filterStatus').textContent=selected.size?`${mode==='all'?'AND':'OR'} ${selected.size} 个标签`:''}
function showReaderPage(){const box=$('#pages');box.innerHTML='';if(!readerFiles.length){box.innerHTML='<div class="empty">没有支持的图片。</div>';return}if(readerMode==='page'){const file=readerFiles[readerIndex],im=document.createElement('img');im.alt=file;im.src='/image/'+enc(editing.path)+'/'+encodeURIComponent(file);box.append(im);$('#pageStatus').textContent=`${readerIndex+1} / ${readerFiles.length} · ${file}`;$('#prevPage').disabled=readerIndex===0;$('#nextPage').disabled=readerIndex===readerFiles.length-1}else{for(const file of readerFiles){const im=document.createElement('img');im.loading='lazy';im.alt=file;im.src='/image/'+enc(editing.path)+'/'+encodeURIComponent(file);box.append(im)}$('#pageStatus').textContent=`共 ${readerFiles.length} 页`}}
async function openManga(f){savedBrowseScroll=window.scrollY;localStorage.setItem('las-browse-scroll',savedBrowseScroll);localStorage.setItem('las-library-page',libraryPage);stopAuto();$('#library').classList.add('hidden');$('#top').classList.add('hidden');$('#reader').classList.remove('hidden');editing=f;$('#readerTitle').textContent=f.name;$('#pages').innerHTML='<div class="empty">正在加载图片…</div>';try{readerFiles=await api('/api/images?path='+encodeURIComponent(f.path));readerIndex=0;showReaderPage()}catch(e){$('#pages').textContent=e.message}window.scrollTo(0,0)}
function renderEdit(){const box=$('#editTags');box.innerHTML='';const have=new Set((editing.tags||[]).map(x=>x.id));for(const [group,items] of groupedTags())addCollapsibleGroup(box,group,items,t=>{const row=document.createElement('label');row.className='tagrow';const cb=document.createElement('input');cb.type='checkbox';cb.value=t.id;cb.checked=have.has(t.id);const span=document.createElement('span');span.textContent=t.name;row.append(cb,span);return row})}
function stopAuto(){if(autoTimer){clearInterval(autoTimer);autoTimer=null}$('#autoScroll').textContent='自动滚动'}
function startAuto(){stopAuto();const speed=Number($('#scrollSpeed').value);autoTimer=setInterval(()=>window.scrollBy(0,speed/10),100);$('#autoScroll').textContent='停止滚动'}
$('#search').oninput=()=>{libraryPage=1;localStorage.setItem('las-library-page','1');render()};$('#refresh').onclick=load;$('#librarySort').onchange=()=>{libraryPage=1;localStorage.setItem('las-library-page','1');load()};$('#prevLibrary').onclick=()=>{if(libraryPage>1){libraryPage--;render();localStorage.setItem('las-browse-scroll','0');window.scrollTo(0,0)}};$('#nextLibrary').onclick=()=>{const q=$('#search').value.trim().toLowerCase(),pages=Math.max(1,Math.ceil(folders.filter(x=>x.name.toLowerCase().includes(q)).length/PAGE_SIZE));if(libraryPage<pages){libraryPage++;render();localStorage.setItem('las-browse-scroll','0');window.scrollTo(0,0)}};$('#jumpLibrary').onclick=()=>{const q=$('#search').value.trim().toLowerCase(),pages=Math.max(1,Math.ceil(folders.filter(x=>x.name.toLowerCase().includes(q)).length/PAGE_SIZE)),target=Math.min(pages,Math.max(1,Number($('#libraryPageInput').value)||1));libraryPage=target;render();localStorage.setItem('las-browse-scroll','0');window.scrollTo(0,0)};$('#libraryPageInput').onkeydown=e=>{if(e.key==='Enter')$('#jumpLibrary').click()};$('#tagFilter').onclick=()=>{$('#tagDialog').showModal();renderFilterTags()};$('#closeFilter').onclick=async()=>{await applyFilter();$('#tagDialog').close()};$('#clearFilter').onclick=async()=>{selected.clear();await applyFilter();renderFilterTags()};$('#modeAny').onclick=()=>{mode='any';$('#modeAny').classList.add('on');$('#modeAll').classList.remove('on')};$('#modeAll').onclick=()=>{mode='all';$('#modeAll').classList.add('on');$('#modeAny').classList.remove('on')};$('#newTag').onclick=()=>{$('#newTagName').value='';$('#newTagCategory').value='';$('#newTagDialog').showModal()};$('#closeNew').onclick=()=>$('#newTagDialog').close();$('#saveNew').onclick=async()=>{try{await api('/api/tags',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:$('#newTagName').value,category:$('#newTagCategory').value})});$('#newTagDialog').close();await load()}catch(e){alert(e.message)}};$('#manage').onclick=()=>{renderEdit();$('#editDialog').showModal()};$('#closeEdit').onclick=()=>$('#editDialog').close();$('#saveEdit').onclick=async()=>{try{const ids=[...$('#editTags').querySelectorAll('input:checked')].map(x=>x.value);const d=await api('/api/folder-tags',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:editing.path,tag_ids:ids})});editing.tags=d.tags;$('#editDialog').close();await load()}catch(e){alert(e.message)}};$('#readMode').onclick=()=>{readerMode=readerMode==='continuous'?'page':'continuous';$('#readMode').textContent=readerMode==='page'?'连续阅读':'翻页';$('#pageNav').classList.toggle('hidden',readerMode!=='page');showReaderPage()};$('#autoScroll').onclick=()=>autoTimer?stopAuto():startAuto();$('#scrollSpeed').onchange=()=>{if(autoTimer)startAuto()};$('#prevPage').onclick=()=>{if(readerIndex>0){readerIndex--;showReaderPage()}};$('#nextPage').onclick=()=>{if(readerIndex<readerFiles.length-1){readerIndex++;showReaderPage()}};$('#back').onclick=()=>{stopAuto();$('#reader').classList.add('hidden');$('#library').classList.remove('hidden');$('#top').classList.remove('hidden');editing=null;requestAnimationFrame(()=>window.scrollTo(0,Number(localStorage.getItem('las-browse-scroll')||savedBrowseScroll)))};$('#topBtn').onclick=()=>window.scrollTo({top:0,behavior:'smooth'});$('#pageNav').classList.add('hidden');load();
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    root = None
    store = None

    def log_message(self, fmt, *args): print("%s - %s" % (self.address_string(), fmt % args))
    def send_json(self, obj, status=200):
        data=json.dumps(obj,ensure_ascii=False).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data)
    def body(self):
        n=int(self.headers.get('Content-Length','0'));return json.loads(self.rfile.read(n) or b'{}')
    def safe_folder(self, rel):
        p=(self.root / rel).resolve();p.relative_to(self.root)
        if not p.is_dir(): raise FileNotFoundError
        return p
    @staticmethod
    def recognized_index(folder):
        """Match Local Asset Search's GlobalIndex from folder/work-id.json."""
        try:
            meta = folder / 'work-id.json'
            if not meta.is_file(): return None
            data = json.loads(meta.read_text(encoding='utf-8-sig'))
            for key, value in data.items() if isinstance(data, dict) else ():
                if key.casefold() == 'globalindex':
                    return int(value)
        except (OSError, ValueError, TypeError):
            pass
        return None
    def library(self):
        result=[]; paths=[]
        dirs=sorted((p for p in self.root.iterdir() if p.is_dir()),key=lambda p:sort_key(p.name))
        for folder in dirs:
            imgs=sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),key=lambda p:sort_key(p.name))
            if imgs: result.append({'name':folder.name,'path':folder.name,'count':len(imgs),'cover':imgs[0].name});paths.append(folder)
        loose=sorted((p for p in self.root.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),key=lambda p:sort_key(p.name))
        if loose: result.insert(0,{'name':'根目录图片','path':'.','count':len(loose),'cover':loose[0].name});paths.insert(0,self.root)
        query=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        sort_mode=query.get('sort',['global'])[0]
        if sort_mode == 'global':
            paired=list(zip(result,paths))
            paired.sort(key=lambda pair: (self.recognized_index(pair[1]) is None,
                                          self.recognized_index(pair[1]) if self.recognized_index(pair[1]) is not None else 2**63-1,
                                          sort_key(pair[0]['name'])))
            result=[pair[0] for pair in paired];paths=[pair[1] for pair in paired]
        elif sort_mode == 'name':
            paired=sorted(zip(result,paths), key=lambda pair: sort_key(pair[0]['name']))
            result=[pair[0] for pair in paired];paths=[pair[1] for pair in paired]
        tagmap=self.store.tag_map_for_paths(paths)
        for item,p in zip(result,paths): item['tags']=tagmap.get(canonical(p).casefold(),[]);item['assetId']=self.store.tags_for_path(p)[0]
        ids={int(x) for x in query.get('tag_ids',[''])[0].split(',') if x};mode=query.get('mode',['any'])[0]
        if ids:
            if mode == 'all': result=[x for x in result if ids <= {t['id'] for t in x['tags']}]
            else: result=[x for x in result if ids & {t['id'] for t in x['tags']}]
        return result
    def do_GET(self):
        u=urllib.parse.urlparse(self.path);p=u.path
        try:
            if p=='/':
                data=PAGE.encode();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
            if p=='/api/tags': self.send_json(self.store.list_tags());return
            if p=='/api/library': self.send_json(self.library());return
            if p=='/api/folder-tags':
                rel=urllib.parse.parse_qs(u.query).get('path',[''])[0];folder=self.root if rel=='.' else self.safe_folder(rel);aid,ts=self.store.tags_for_path(folder);self.send_json({'assetId':aid,'tags':ts});return
            if p=='/api/images':
                qs=urllib.parse.parse_qs(u.query);rel=qs.get('path',[''])[0];folder=self.root if rel=='.' else self.safe_folder(rel);files=[x.name for x in folder.iterdir() if x.is_file() and x.suffix.lower() in IMAGE_EXTS];
                if qs.get('sort',['recognized'])[0] == 'recognized': files.sort(key=sort_key)
                self.send_json(files);return
            if p.startswith('/image/'):
                parts=[urllib.parse.unquote(x) for x in p[7:].split('/')];target=self.root.joinpath(*parts).resolve();target.relative_to(self.root)
                if not target.is_file() or target.suffix.lower() not in IMAGE_EXTS: raise FileNotFoundError
                data=target.read_bytes();self.send_response(200);self.send_header('Content-Type',mimetypes.guess_type(target.name)[0] or 'application/octet-stream');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','public,max-age=3600');self.end_headers();self.wfile.write(data);return
            self.send_error(404)
        except (ValueError,FileNotFoundError,PermissionError): self.send_json({'error':'请求路径无效或不存在'},404)
        except Exception as e: self.send_json({'error':str(e)},500)
    def do_POST(self):
        try:
            if self.path=='/api/tags':
                d=self.body();self.send_json(self.store.create_tag(d.get('name'),d.get('category','')),201);return
            if self.path=='/api/folder-tags':
                d=self.body();rel=str(d.get('path',''));folder=self.root if rel=='.' else self.safe_folder(rel);aid,tags=self.store.set_tags(folder,d.get('tag_ids',[]));self.send_json({'assetId':aid,'tags':tags});return
            self.send_error(404)
        except (ValueError,FileNotFoundError,PermissionError) as e: self.send_json({'error':str(e)},400)
        except Exception as e: self.send_json({'error':str(e)},500)


def local_ips():
    out=set()
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('192.0.2.1',80));out.add(s.getsockname()[0]);s.close()
    except OSError: pass
    return sorted(x for x in out if not x.startswith('127.'))


def main():
    ap=argparse.ArgumentParser(description='在局域网内浏览漫画并共用 Local Asset Search 标签数据库')
    ap.add_argument('folder',nargs='?',help='漫画根目录，例如 D:\\Manga');ap.add_argument('--port',type=int,default=8080);ap.add_argument('--db',help='assets.db 的完整路径，默认使用桌面项目的 LocalAssetSearch 数据目录')
    a=ap.parse_args();folder=a.folder or input('请输入漫画根目录路径：').strip().strip('"');root=Path(os.path.expandvars(os.path.expanduser(folder))).resolve()
    if not root.is_dir(): raise SystemExit(f'目录不存在或不是文件夹：{root}')
    db=Path(os.path.expandvars(a.db)).expanduser() if a.db else default_db_path();Handler.root=root;Handler.store=TagStore(db)
    server=ThreadingHTTPServer(('0.0.0.0',a.port),Handler);print('\n漫画服务器已启动');print(f'漫画目录：{root}');print(f'标签数据库：{db.resolve()}');bak=Handler.store._backup_before_write();print(f'首次写入前备份：{bak or "已有备份或数据库尚不存在"}')
    print(f'本机访问：http://127.0.0.1:{a.port}');[print(f'手机访问：http://{ip}:{a.port}') for ip in local_ips()];print('\n保持此窗口运行；按 Ctrl+C 停止服务器。')
    try: server.serve_forever()
    except KeyboardInterrupt: print('\n服务器已停止。')
    finally: server.server_close()


if __name__=='__main__': main()
