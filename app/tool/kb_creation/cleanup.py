import os

def cleanup_paths(*paths):
    """只删除当前文件产生的路径，不影响其它文件"""
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
                print(f"[CLEANUP] Removed file: {p}")
            except Exception as e:
                print(f"[CLEANUP WARNING] Cannot remove {p}: {e}")

