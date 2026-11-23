"""教师作业管理路由（组合器）。

原单文件 2134 行已按功能域拆分为：
- admin_assignments_common.py  共享辅助函数
- admin_assignments_crud.py    作业 CRUD / 附件 / 发布与批量发布 / 删除 / 批量清除提交 / 统计 / 数据导出
- admin_assignments_grading.py 提交查看 / 人工批改 / AI 批改
- admin_assignments_export.py  优秀作业打包 / 评分结果导出
- admin_assignments_transfer.py 作业批量导入/导出（数据迁移）

本文件保持 `router` 导出名不变，main.py 无需改动。
注意：子路由按 include 顺序合并，静态路径（/stats、/export、/batch-delete、
/export-all、/import 等）必须先于动态路径 /{aid} 注册，故 include 顺序不可随意调整。
"""
from fastapi import APIRouter

from .admin_assignments_transfer import router as _transfer_router
from .admin_assignments_crud import router as _crud_router
from .admin_assignments_grading import router as _grading_router
from .admin_assignments_export import router as _export_router

router = APIRouter(tags=["admin-assignments"])
# 必须先于 _crud_router 注册：GET /export-all 若在 GET /{aid} 之后会被当作 aid 解析
router.include_router(_transfer_router)  # /export-all /import（作业批量导入导出）
router.include_router(_crud_router)      # /stats /export /submissions/batch-delete /{aid} ...
router.include_router(_grading_router)   # /{aid}/submissions /{aid}/grade/{sub_id} ...
router.include_router(_export_router)    # /{aid}/export-excellent /{aid}/export-gradings ...
