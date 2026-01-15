import logging
from motor.motor_asyncio import AsyncIOMotorClient
from .settings import settings

logger = logging.getLogger(__name__)

class Database:
    client: AsyncIOMotorClient = None
    db = None

    @classmethod
    async def connect(cls):
        if cls.client is None:
            try:
                cls.client = AsyncIOMotorClient(settings.MONGO_URI)
                # 测试连接
                await cls.client.admin.command('ping')
                cls.db = cls.client.get_default_database()
                logger.info("成功连接到 MongoDB")
            except Exception as e:
                logger.error(f"无法连接到 MongoDB: {e}")
                raise e

    @classmethod
    async def close(cls):
        if cls.client is not None:
            cls.client.close()
            cls.client = None
            cls.db = None
            logger.info("MongoDB 连接已关闭")

    @classmethod
    def get_activity_collection(cls, wallet_address: str):
        collection_name = f"user_activities_{wallet_address.lower()}"
        return cls.db[collection_name]

    @classmethod
    def get_position_collection(cls, wallet_address: str):
        collection_name = f"user_positions_{wallet_address.lower()}"
        return cls.db[collection_name]


db = Database
