"""SQL agent 实现包（原 app/texttosql，已并入编排器）

把 MySQL 库的「表结构文档 + 样例数据」整理成适合喂给大模型的 Table Profile。
不直接使用 CREATE TABLE 原文：建表语句噪声多、缺少业务含义。
"""

from .router import router

__all__ = ["router"]
