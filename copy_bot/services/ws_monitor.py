import asyncio
import json
import logging
import time
from typing import Set, Dict, Any
import websockets
from ..config.settings import settings
from ..config.db import db
from ..utils.fetch_data import fetch_data

logger = logging.getLogger(__name__)

# WebSocket 频道常量
USER_CHANNEL = "user"      # 用户频道
MARKET_CHANNEL = "market"  # 市场频道

class WebSocketMonitor:
    """
    Polymarket WebSocket 监听器
    根据官方文档实现: https://docs.polymarket.com/quickstart/websocket/WSS-Quickstart
    """

    def __init__(self, client_creds: Dict[str, str]):
        # 正确的WebSocket URL格式
        self.base_ws_url = "wss://ws-subscriptions-clob.polymarket.com"
        self.user_ws_url = f"{self.base_ws_url}/ws/{USER_CHANNEL}"
        self.market_ws_url = f"{self.base_ws_url}/ws/{MARKET_CHANNEL}"

        # API 认证信息
        self.auth = {
            "apiKey": client_creds.get("key", ""),
            "secret": client_creds.get("secret", ""),
            "passphrase": client_creds.get("passphrase", "")
        }

        self.running = False
        self.ws = None
        self.monitored_addresses: Set[str] = set(settings.USER_ADDRESSES)
        self.reconnect_delay = 5
        self.max_reconnect_delay = 60
        self.use_polling_fallback = True  # 直接使用HTTP轮询模式

        logger.info("📡 HTTP轮询监控器已初始化")

    async def start(self):
        """启动 HTTP 轮询监控"""
        self.running = True

        if not self.use_polling_fallback:
            logger.info("🔌 正在启动WebSocket监控器 (用户频道)...")

            while self.running:
                try:
                    await self._connect_and_listen()
                except websockets.exceptions.ConnectionClosedError as e:
                    # 服务器关闭连接
                    logger.warning(f"🔴 WebSocket连接关闭 (服务器端)")
                    logger.warning(f"   代码: {e.code}, 原因: {e.reason}")
                    if self.running:
                        await self._handle_reconnect(f"ConnectionClosed: code={e.code}")
                except websockets.exceptions.ConnectionClosedOK as e:
                    # 正常关闭
                    logger.info(f"✅ WebSocket正常关闭")
                    if self.running:
                        await self._handle_reconnect("正常关闭后重连")
                except websockets.exceptions.InvalidURI as e:
                    logger.error(f"❌ WebSocket URL无效: {e}")
                    logger.error(f"   URL: {self.user_ws_url}")
                    if self.running:
                        await self._handle_reconnect("无效URL")
                except websockets.exceptions.InvalidHandshake as e:
                    logger.error(f"❌ WebSocket握手失败: {e}")
                    logger.error(f"   可能原因: 认证信息错误或服务器拒绝连接")
                    if self.running:
                        await self._handle_reconnect("握手失败")
                except (OSError, ConnectionError) as e:
                    logger.error(f"❌ 网络错误: {e}")
                    if self.running:
                        await self._handle_reconnect("网络错误")
                except Exception as e:
                    logger.error(f"⚠️  WebSocket未知错误: {type(e).__name__}: {e}")
                    import traceback
                    logger.error(f"   堆栈:\n{traceback.format_exc()}")
                    if self.running:
                        await self._handle_reconnect(f"未知错误: {type(e).__name__}")
        else:
            logger.info("📡 使用HTTP轮询模式 (WebSocket已禁用)")

        # 使用轮询模式
        await self._start_polling_fallback()

    async def stop(self):
        """停止监听"""
        logger.info("🛑 正在停止监控器...")
        self.running = False

        if self.ws:
            await self.ws.close()

    async def _connect_and_listen(self):
        """建立 WebSocket 连接并监听消息"""
        logger.info(f"🔗 正在连接到 {self.user_ws_url}...")

        # 增加超时设置
        async with websockets.connect(
            self.user_ws_url,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=10,
            max_size=10_000_000  # 10MB max message size
        ) as websocket:
            self.ws = websocket
            logger.info("✅ WebSocket连接成功")

            # 重置重连延迟
            self.reconnect_delay = 5

            # 订阅用户频道
            await self._subscribe_to_user_channel(websocket)

            # 启动ping任务
            ping_task = asyncio.create_task(self._ping_loop(websocket))

            # 监听消息
            try:
                async for message in websocket:
                    if not self.running:
                        break

                    logger.debug(f"📨 收到消息: {message[:200]}...")  # 记录前200字符

                    try:
                        await self._process_message(message)
                    except Exception as e:
                        logger.error(f"处理消息时出错: {e}")
            finally:
                ping_task.cancel()

    async def _subscribe_to_user_channel(self, websocket):
        """
        订阅用户频道 (需要认证)
        格式: {"markets": [], "type": "user", "auth": {...}}
        """
        # 用户频道可以传入空的 markets 数组来获取所有用户活动
        subscribe_msg = {
            "markets": [],  # 空数组表示不过滤市场
            "type": USER_CHANNEL,
            "auth": self.auth
        }

        logger.info(f"📤 发送订阅消息: {json.dumps({**subscribe_msg, 'auth': {'apiKey': subscribe_msg['auth'].get('key', '')[:10] + '...', 'secret': '***', 'passphrase': '***'}})}")

        await websocket.send(json.dumps(subscribe_msg))
        logger.info(f"📢 已订阅用户频道，共监控 {len(self.monitored_addresses)} 个地址")

    async def _ping_loop(self, websocket):
        """每10秒发送PING保持连接"""
        try:
            while self.running and websocket.open:
                await websocket.send("PING")
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Ping错误: {e}")

    async def _process_message(self, message: str):
        """
        处理接收到的 WebSocket 消息
        """
        try:
            # 处理PING响应
            if message.strip() == "PONG":
                return

            data = json.loads(message)

            # 检查消息类型
            msg_type = data.get("type") or data.get("event")

            if msg_type in ["activity", "trade"]:
                await self._handle_user_activity(data)
            elif msg_type == "subscription":
                logger.info(f"📢 订阅确认: {data}")
            elif msg_type == "error":
                logger.error(f"❌ WebSocket错误: {data}")
            else:
                logger.debug(f"📨 未知消息类型: {msg_type}, 数据: {data}")

        except json.JSONDecodeError as e:
            logger.error(f"解析消息失败: {e}")
        except Exception as e:
            logger.error(f"处理消息时出错: {e}")

    async def _handle_user_activity(self, data: dict):
        """
        处理用户活动事件
        """
        try:
            # 根据实际API响应格式调整
            activity = data.get("data", data) if isinstance(data, dict) else {}
            if not activity:
                return

            # 只处理 TRADE 类型
            if activity.get("type") != "TRADE":
                return

            # 检查时间戳（太旧的忽略）
            timestamp = activity.get("timestamp", 0)
            if isinstance(timestamp, str):
                timestamp = int(timestamp)
            if time.time() - timestamp > (settings.TOO_OLD_TIMESTAMP * 3600):
                return

            # 获取交易者地址
            trader_address = activity.get("proxyWallet", activity.get("user", "")).lower()

            # 检查是否是我们监控的地址
            if trader_address not in [addr.lower() for addr in self.monitored_addresses]:
                return

            # 获取集合并检查是否已存在
            collection = db.get_activity_collection(trader_address)

            # 使用 transactionHash + conditionId + side 作为唯一标识
            query = {
                "transactionHash": activity.get("transactionHash"),
                "conditionId": activity.get("conditionId"),
                "side": activity.get("side")
            }

            exists = await collection.find_one(query)
            if exists:
                return  # 已存在，跳过

            # 添加我们的跟踪字段
            activity["bot"] = False
            activity["botExcutedTime"] = 0
            activity["myBoughtSize"] = 0

            # 插入数据库
            await collection.insert_one(activity)

            logger.info(
                f"📥 [WS] 检测到 {trader_address[:6]}... 的新交易: "
                f"{activity.get('side')} {activity.get('asset', 'N/A')[:20]}..."
            )

        except Exception as e:
            logger.error(f"处理活动时出错: {e}")

    async def _handle_reconnect(self, reason: str):
        """处理重连逻辑"""
        logger.warning(f"🔄 {self.reconnect_delay} 秒后重连 (原因: {reason})")

        await asyncio.sleep(self.reconnect_delay)

        # 指数退避，但不超过最大延迟
        self.reconnect_delay = min(self.reconnect_delay * 2, self.max_reconnect_delay)

    async def _start_polling_fallback(self):
        """
        轮询后备方案：使用 HTTP API 轮询用户活动
        智能轮询：有新交易时加快，无活动时降低频率
        """
        logger.info("📡 使用HTTP轮询作为备用方案...")

        # 智能轮询参数
        base_interval = settings.FETCH_INTERVAL
        current_interval = base_interval
        no_activity_count = 0
        max_interval = 10  # 最大轮询间隔（秒）

        while self.running:
            new_trades_found = False

            try:
                tasks = []
                for address in self.monitored_addresses:
                    tasks.append(self._check_user_activity(address))

                results = await asyncio.gather(*tasks, return_exceptions=True)

                # 检查是否有新交易
                for result in results:
                    if isinstance(result, int) and result > 0:
                        new_trades_found = True
                        break

                # 动态调整轮询间隔
                if new_trades_found:
                    if current_interval != base_interval:
                        logger.info(f"🔄 新交易检测到，加快轮询: {int(current_interval)}s → {base_interval}s")
                    current_interval = base_interval  # 有新交易，加快轮询
                    no_activity_count = 0
                else:
                    no_activity_count += 1
                    # 无活动时逐步降低轮询频率（最多10秒）
                    if no_activity_count > 5 and int(current_interval) < max_interval:
                        old_interval = int(current_interval)
                        current_interval = min(current_interval * 1.5, max_interval)
                        if int(current_interval) != old_interval:
                            logger.info(f"💤 无新交易，降低轮询频率: {old_interval}s → {int(current_interval)}s")

            except Exception as e:
                logger.error(f"轮询错误: {e}")
                # 出错时增加间隔，避免频繁请求
                current_interval = min(current_interval * 2, max_interval)

            # 等待下一次轮询
            await asyncio.sleep(int(current_interval))

    async def _check_user_activity(self, address: str) -> int:
        """
        检查指定用户的交易活动（轮询模式）
        返回新交易数量
        """
        new_trades_count = 0
        try:
            url = f"https://data-api.polymarket.com/activity?user={address}&limit=20"
            data = await fetch_data(url)

            if not data:
                return 0

            collection = db.get_activity_collection(address)

            for item in data:
                # 只处理 TRADE 类型
                if item.get("type") != "TRADE":
                    continue

                # 检查时间戳
                ts = item.get("timestamp", 0)
                if time.time() - ts > (settings.TOO_OLD_TIMESTAMP * 3600):
                    continue

                # 检查是否已存在
                query = {
                    "transactionHash": item.get("transactionHash"),
                    "conditionId": item.get("conditionId"),
                    "side": item.get("side")
                }

                exists = await collection.find_one(query)
                if exists:
                    continue

                # 添加跟踪字段
                item["bot"] = False
                item["botExcutedTime"] = 0
                item["myBoughtSize"] = 0

                # 插入数据库
                await collection.insert_one(item)
                new_trades_count += 1
                logger.info(f"📥 [轮询] {address[:6]}...的新交易: {item.get('side')} {item.get('asset', 'N/A')[:20]}...")

            return new_trades_count

        except Exception as e:
            logger.error(f"检查 {address[:6]}... 时出错: {e}")
            return 0


# 全局监听器实例
ws_monitor: WebSocketMonitor = None

async def start_websocket_monitor(client_creds: Dict[str, str]):
    """
    启动监听的主函数
    """
    global ws_monitor

    if ws_monitor is None:
        ws_monitor = WebSocketMonitor(client_creds)

    await ws_monitor.start()

async def stop_websocket_monitor():
    """
    停止监听
    """
    global ws_monitor

    if ws_monitor:
        await ws_monitor.stop()
        ws_monitor = None
