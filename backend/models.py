"""数据模型定义（MongoDB 文档结构）。"""
from datetime import datetime
from typing import List, Dict, Any
from bson import ObjectId


class PyObjectId(ObjectId):
    """MongoDB ObjectId 类型。"""
    @classmethod
    def __get_validators__(cls):
        yield cls.validate

    @classmethod
    def validate(cls, v):
        if not ObjectId.is_valid(v):
            raise ValueError("Invalid ObjectId")
        return ObjectId(v)


def to_dict(doc: Dict[str, Any]) -> Dict[str, Any]:
    """将 MongoDB 文档转换为普通字典，处理 ObjectId 和 datetime。"""
    if doc is None:
        return {}
    result = dict(doc)
    if "_id" in result:
        result["id"] = str(result.pop("_id"))
    for k, v in result.items():
        if isinstance(v, ObjectId):
            result[k] = str(v)
        elif isinstance(v, datetime):
            result[k] = v
    return result


def serialize_docs(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """序列化多个文档。"""
    return [to_dict(doc) for doc in docs]
