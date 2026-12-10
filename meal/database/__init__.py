"""数据库层：表结构、连接、食材仓库、保质期表、用户画像。

外部统一从这里导入：from meal.database import Pantry, ProfileBook, ShelfLifeBook
"""

from .engine import make_engine
from .models import Base, PantryItem, ProfileEntry, ShelfLife
from .pantry import Pantry, days_left, item_to_dict
from .profile import ProfileBook, profile_entry_to_dict
from .shelf_life import ShelfLifeBook, shelf_life_to_dict

__all__ = ["Base", "Pantry", "PantryItem", "ProfileBook", "ProfileEntry", "ShelfLife", "ShelfLifeBook",
           "days_left", "item_to_dict", "make_engine", "profile_entry_to_dict", "shelf_life_to_dict"]
