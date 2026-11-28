"""部署沙箱默认启动入口；实际服务实现在 server.py。

沙箱以 `python main.py` 启动，故此处仅做转调，保持单一服务实现。
"""
from server import main

if __name__ == "__main__":
    main()
