"""因子层。

每个模块对应方案里的一类因子，彼此独立、单独 try/except，
任何一路挂掉只影响 snapshot 的 `meta.missing`，不影响整体返回。
"""
