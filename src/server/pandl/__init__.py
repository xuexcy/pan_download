"""pan_download：多网盘下载池。

只做三件事：向 OpenList 取目录/直链/容量、把链接交给 aria2、按批次推进状态机。
各网盘的签名、指纹、Cookie 全部由 OpenList 驱动负责，这里不重写。
"""

__all__ = ["__version__"]
__version__ = "0.1.0"
