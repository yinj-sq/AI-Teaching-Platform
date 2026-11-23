"""生成示例学生名单 sample_students.xlsx：3 个班共 180 人。"""
from openpyxl import Workbook
from openpyxl.styles import Font

CLASSES = [("计科2101", 60), ("软件2102", 60), ("人工智能2101", 60)]
SURNAMES = list("赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜")
GIVEN = ["俊宇","梓涵","欣怡","志强","婉婷","睿哲","思琪","俊杰","雨萱","昊然","佳怡","雅琪","宇航","梦琪","浩然","欣然","雨欣","子轩","可馨","博文","诗涵","俊豪","雪梅","泽宇","煜城","紫涵","沐阳","奕辰","若汐","明轩"]

import random
random.seed(42)

wb = Workbook(); ws = wb.active; ws.title = "学生名单"
# 终审十七批（P3）：表头补「年级」列——parse_student_file 的 REQUIRED_COLUMNS
# 要求四列（学号/姓名/班级/年级），原三列表样例经 /admin/students/import 导入
# 必然 400「缺少必填列：年级」，示例数据流程不可用。
ws.append(["学号", "姓名", "班级", "年级"])
for c in ws[1]:
    c.font = Font(bold=True)

for cls, n in CLASSES:
    prefix = "21" if "2101" in cls else "22"
    base = "01" if "计科" in cls else ("02" if "软件" in cls else "03")
    for i in range(1, n + 1):
        sid = f"20{prefix}{base}{i:03d}"
        name = random.choice(SURNAMES) + random.choice(GIVEN)
        ws.append([sid, name, cls, ""])

for col in ws.columns:
    ws.column_dimensions[col[0].column_letter].width = 18

wb.save("data/sample_students.xlsx")
print("已生成 data/sample_students.xlsx，共 180 名学生")
