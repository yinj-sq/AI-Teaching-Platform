# Python 练习题库数据说明

本目录是学生端「🧪 Python 题库」的数据源，由学校提供的
`2025级Python正考题汇总.doc`、答案卷及 `python/<文件夹>/<程序>.py` 生成。

## 文件

| 文件 | 说明 |
|---|---|
| `questions.json` | 题库正文：题目描述、模板、逐空答案、图片文件名、难度与知识点 |
| `knowledge_graph.json` | 知识点图谱：14 个规范知识点、先修关系、难度标签与原始标签映射 |
| `images/` | 题目插图（PNG），由 `questions.json` 的 `images` 引用 |

## questions.json 结构

```json
{
  "meta": {"name": "...", "source": "...", "count": 123},
  "questions": [
    {
      "id": "q100",
      "folder": "100",
      "title": "100 · 短跑等级",
      "knowledge": "转换函数，条件表达式，分支语句",
      "knowledge_points": ["io", "datatype", "condition", "branch"],
      "difficulty": 1,
      "description": "题目文字（不含代码）",
      "template": "x = ①(input(...))\nif ②: ...",
      "file_name": "短跑等级.py",
      "images": ["q100_1.png"],
      "blanks": [
        {"label": "①", "answers": ["float"]},
        {"label": "②", "answers": ["x <= 7.3", "7.3 >= x"]}
      ]
    }
  ]
}
```

- `template`：学生看到的代码模板，用 ①-⑩ 标出填空；
- `blanks[].answers`：第一个为主答案，其余为可接受的等价写法；
- `difficulty`：1=基础、2=进阶、3=挑战（由题目结构自动分层，可按需人工调整）；
- `knowledge_points`：规范化知识点 id 列表，必须存在于 `knowledge_graph.json` 的 `nodes` 中；
- 学生每次运行、提交自测、查看答案都会写入练习留痕（`python_practice_attempts` / `python_practice_progress`），用于错题本与学情分析；
- `images`：`images/` 下的文件名，接口会转成 data URL 返回；
- 学生端不返回答案，`/student/python-bank/{id}/answer` 才返回完整代码。

## 更新题库

替换 `questions.json` 后无需重启：接口按文件 mtime 自动重新加载。
新增图片放进 `images/` 并在 `images` 数组中写文件名即可。
