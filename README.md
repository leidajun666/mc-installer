# mc-installer

Minecraft Java 版自动安装脚本，直接装进你的 **PCL / PCL2 / PCL CE** 游戏目录。

每次运行自动查询 Mojang 官方版本清单：**有新正式版就把新版本下载进去，已经装好就什么都不做**。全程按官方 SHA-1 校验，且严格「只新增、不修改」——已有版本、已有文件一律不动。

> 非官方工具，与 Mojang / Microsoft / PCL 无关。只从 Mojang 官方源下载元数据与文件，不分发任何游戏内容，也不绕过正版验证。

## 特点

- **自动定位 PCL**：扫描常见位置找到 PCL 配置目录，读取 `config.v1.yml` 的 `LaunchFolderSelect` 解析游戏目录（兼容 PCL CE 的 `<启动器目录>/PCL/config.v1.yml` 布局）。
- **自动下载新版**：不带参数 = 取官方清单里的最新正式版；已安装则跳过，零写入。
- **不改动原文件**：
  - 目标文件只要已存在就跳过，绝不覆盖、绝不改写；
  - 版本目录已存在时只读不写（连版本 json 都不会被重写）；
  - 依赖库 / 资源索引 / 资源对象同样只补缺失项；
  - 已有文件与官方校验不一致时，只提示不修改。
- **完整校验**：客户端 jar、版本 json、依赖库、资源索引、每个资源对象全部按官方 SHA-1 校验；缺失文件才算失败。
- **可重复运行**：天然幂等，断网或中断后重跑即可续传（已下载的文件不会重复下载）。
- **Java 检查**：从 PCL 配置、游戏目录 runtime 和 PATH 里找可用的 Java，并对照版本要求给出提示。

## 用法

### 双击批处理（Windows）

```
一键安装.bat
```

不询问版本号，直接自动检查并安装最新正式版。也可以带参数：

```bat
一键安装.bat latest-snapshot
一键安装.bat 26.4
```

### 命令行

需要 Python 3.10+（仅用标准库，无第三方依赖）。

```bash
python install_mc.py                    # 自动下载最新正式版
python install_mc.py latest-snapshot    # 自动下载最新快照
python install_mc.py 26.4               # 安装指定版本
python install_mc.py --detect-only      # 只看定位结果 / Java / 最新版是否已装
```

手动指定路径：

```bash
python install_mc.py --pcl "D:\mcwor\PCL"
python install_mc.py --game-dir "D:\mcwor\.minecraft"
python install_mc.py --jobs 16          # 并发下载线程数（默认 8）
```

## 工作流程

1. 定位 PCL 配置目录与游戏目录；
2. 拉取 [Mojang 版本清单](https://piston-meta.mojang.com/mc/game/version_manifest_v2.json)，确定目标版本；
3. 若该版本目录已存在：只读取校验，不写入；若不存在：原样下载官方版本 json 与客户端 jar；
4. 补齐该版本所需的 Windows 依赖库；
5. 下载资源索引，并补下缺失的资源对象；
6. 最终完整性检查：列出缺失文件（报错）与校验不一致的已有文件（仅提示，不修改）。

## 目录结构

```
mc-installer/
├── install_mc.py     # 安装脚本（单文件，标准库）
├── 一键安装.bat      # Windows 双击入口
├── LICENSE           # MIT
└── README.md
```

## 说明与限制

- 面向 Windows + PCL 系启动器编写；`--game-dir` 也可用于手动指定任意 `.minecraft` 目录。
- 下载源为 Mojang 官方服务器（版本清单有主备两个地址）。若网络需要代理，请自行配置系统代理或环境变量。
- 「不动原文件」意味着脚本不会修复被外部改坏的已有文件，只会提示；需要修复请自行删除对应文件后再运行脚本重新获取。
- 仅下载 Java 版原版文件，不包含 Forge / Fabric / NeoForge 等加载器。

## License

[MIT](LICENSE)
