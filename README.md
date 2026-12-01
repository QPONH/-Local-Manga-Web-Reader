# Local Manga Web Reader with Local Asset Search Tags

一个基于 Python 标准库的局域网漫画 Web 阅读器。它可以读取电脑上的漫画文件夹，并直接使用 [Local Asset Search by Tag](https://github.com/QPONH/Local-Asset-Search-by-tag) 的 SQLite 标签数据库。

## 功能

- 手机浏览器访问电脑漫画库
- 支持 JPG、JPEG、PNG、WebP、GIF、BMP、AVIF
- 漫画目录每页 40 本，可输入页码直接跳转
- 按 `work-id.json` 的 `GlobalIndex` 排序
- 漫画名称搜索
- 读取已有 Tag，支持多标签 AND / OR 筛选
- 按 Tag 分类分组，分类可折叠
- 新建 Tag，并为漫画添加或移除多个 Tag
- 连续阅读与单页翻页
- 阅读器自动滚动，可调慢速、中速、快速、极速
- 返回目录时恢复进入漫画前的页码和滚动位置

## 运行环境

- Windows / macOS / Linux
- Python 3.9 或更高版本
- 不需要 Flask 等第三方库

## 启动

```powershell
python manga_server_tagged.py "D:\Manga" --port 8080
```

启动后终端会显示手机访问地址，例如：

```text
http://192.168.137.1:8080
```

电脑和手机连接同一个局域网或手机热点，然后用手机浏览器打开该地址。

如果系统中 `python` 不是可用命令，请使用 Python 的完整路径：

```powershell
C:\Python312\python.exe manga_server_tagged.py "D:\Manga"
```

## 标签数据库

默认数据库路径与 Local Asset Search by Tag 一致：

```text
%LOCALAPPDATA%\LocalAssetSearch\assets.db
```

如果桌面程序使用了回退数据目录，可以显式指定：

```powershell
python manga_server_tagged.py "D:\Manga" --db "C:\实际目录\assets.db"
```

程序使用原项目的核心表：

- `Assets`
- `Tags`
- `AssetTags`

漫画文件夹通过规范化绝对路径映射到 `Assets.Path`。已有路径会复用原 Asset；尚未被桌面项目扫描过的文件夹，只有在首次保存标签时才创建一条 `Kind='folder'` 的 Asset，避免重复记录。

第一次写入已有数据库前，会在同目录生成备份：

```text
assets.before-manga-web-YYYYMMDD-HHMMSS.bak
```

## 识别文件排序

漫画列表中的“按识别文件 GlobalIndex”对应原项目读取的：

```text
漫画文件夹/work-id.json
```

例如：

```json
{
  "WorkId": "example-id",
  "Title": "作品名称",
  "GlobalIndex": 123
}
```

有 `GlobalIndex` 的漫画按该数字升序排列；没有识别文件或字段的漫画排在最后，并按名称自然排序。

## 网络说明

该服务器只监听本机局域网地址，不依赖互联网。请确保 Windows 防火墙允许所使用的端口，并只在可信任的局域网中使用。

## 文件

- `manga_server_tagged.py`：完整可运行的服务器和手机端界面
- `INTEGRATION_NOTES.md`：数据库结构、映射策略和兼容性说明

## 注意事项

- 不要同时让多个实例写入同一个数据库。
- 漫画文件夹改名或移动后，如果没有原项目的 `work-id.json`，服务器只能按新的绝对路径识别它。
- 删除标签会按照原项目数据库的外键关系删除对应 `AssetTags` 关联。
