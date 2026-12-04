"""bili-onebot-bridge：把 AstrBot 接到 B 站私信上的 OneBot v11 协议端。

定位等同于在 QQ 场景下的 NapCat / Lagrange：AstrBot 侧完全不知道对面是 B 站，
看到一个普通 OneBot 私信好友即可。
"""

from .config import Config, load_config

__version__ = "1.1.0"
__all__ = ["Config", "load_config", "__version__"]
