# 参考答案（教师批改用）
scores = [78, 92, 55, 88, 91, 73, 84]

average = sum(scores) / len(scores)
highest = max(scores)
lowest = min(scores)
passed = len([s for s in scores if s >= 60])

print(f"平均分：{average:.2f}")
print(f"最高分：{highest}，最低分：{lowest}")
print(f"及格人数：{passed}")
