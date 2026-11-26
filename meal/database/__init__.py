"""数据库层：表结构、连接、食材仓库。

外部统一从这里导入：from meal.database import Pantry
"""

from .engine import make_engine
from .models import Base, PantryItem
from .pantry import Pantry, days_left, item_to_dict

__all__ = ["Base", "Pantry", "PantryItem", "days_left", "item_to_dict", "make_engine"]
