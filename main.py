import os
import hmac
import hashlib
import json
import uuid
from urllib.parse import parse_qsl, quote
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import (
Update,
Message,
CallbackQuery,
LabeledPrice,
PreCheckoutQuery,
InlineQuery,
InlineQueryResultArticle,
InlineQueryResultVideo,
InputTextMessageContent,
InlineKeyboardMarkup,
InlineKeyboardButton,
WebAppInfo,
)
from dotenv import load_dotenv

from services import (
redis_client,
get_http_client,
close_http_client,
get_today_str,
URL_PATTERN,
parse_social_video,
generate_smart_summary,
record_channel_conversion,
)

load_dotenv()


BOT_TOKEN = os.getenv("BOT_TOKEN", "9000111869:AAFse1R81oL5edA-4TWN9eRjsCBAiLug5VM")
BOT_USERNAME = os.getenv("BOT_USERNAME", "ClipAIBot")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://app.cfc-birth02.kdns.fr")
PROXY_URL = os.getenv("PROXY_URL") or None


ADMIN_IDS = {
    int(uid.strip())
    for uid in os.getenv("ADMIN_IDS", "8673220769").split(",")
    if uid.strip().isdigit()
}

session = AiohttpSession(proxy=PROXY_URL) if PROXY_URL else None
bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher()
router = Router()
dp.include_router(router)

PLANS = {
    "pack_20": {"title": "20 次解析算力包", "credits": 20, "stars": 15},
    "vip_100": {"title": "100 次超值算力包", "credits": 100, "stars": 50},
    "vip_monthly": {"title": "200 次月度算力包", "credits": 200, "stars": 50},
}


# ==========================================
# 1. Mini App initData 后端验签
# ==========================================
def verify_telegram_init_data(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing initData")
    parsed_data = dict(parse_qsl(init_data, strict_parsing=True))
    if "hash" not in parsed_data:
        raise HTTPException(status_code=401, detail="Missing hash")

    received_hash = parsed_data.pop("hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid initData signature")

    return json.loads(parsed_data["user"])


# ==========================================
# 2. 管理员专属经营看板 (/stats)
# ==========================================
@router.message(Command("stats"))
async def cmd_admin_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return

    today = get_today_str()
    total_users = await redis_client.scard("all_users")
    today_new_users = await redis_client.scard(f"new_users:{today}")
    total_ads = int(await redis_client.get("stats:total_ads") or 0)
    total_stars = int(await redis_client.get("stats:total_stars") or 0)
    cache_parse_hits = int(await redis_client.get("stats:cache_hits_parse") or 0)
    cache_ai_hits = int(await redis_client.get("stats:cache_hits_ai") or 0)
    fallback_count = int(await redis_client.get("stats:fallback_success") or 0)

    saved_usd = cache_parse_hits * 0.0005 + cache_ai_hits * 0.0002

    channel_lines = []
    async for key in redis_client.scan_iter(match="channel_stats:*"):
        ch_name = key.split(":", 1)[1]
        ch_data = await redis_client.hgetall(key)
        ch_users = ch_data.get("new_users", 0)
        ch_ads = ch_data.get("ads_watched", 0)
        ch_stars = ch_data.get("stars_spent", 0)
        channel_lines.append(f"• `{ch_name}`：拉新 **{ch_users}** | 广告 **{ch_ads}** | 收入 **⭐{ch_stars}**")

    channels_text = "\n".join(channel_lines) if channel_lines else "• 暂无带参推广渠道数据"

    report = (
        f"📊 **经营与投放数据看板 ({today} UTC)**\n\n"
        f"👥 **用户规模**\n"
        f"• 累计总用户：**{total_users}** 人\n"
        f"• 今日新增：**+{today_new_users}** 人\n\n"
        f"💰 **变现与节省**\n"
        f"• 激励广告完播：**{total_ads}** 次\n"
        f"• Stars 总营收：**⭐ {total_stars}**（约 ${total_stars * 0.013:.2f}）\n"
        f"• 24h 缓存命中：解析 **{cache_parse_hits}** 次 / AI **{cache_ai_hits}** 次（累计省 **${saved_usd:.3f}**）\n"
        f"• 备用节点救活：**{fallback_count}** 次\n\n"
        f"🎯 **各推广渠道 ROI 明细**\n"
        f"{channels_text}"
    )
    await message.answer(report, parse_mode="Markdown")


# ==========================================
# 3. 增长引擎：/start 渠道归因 + 好友裂变
# ==========================================
@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    user_id = message.from_user.id
    user_key = f"user:{user_id}"
    payload = command.args

    is_new_user = not await redis_client.exists(user_key)
    if is_new_user:
        today = get_today_str()
        await redis_client.sadd("all_users", user_id)
        await redis_client.sadd(f"new_users:{today}", user_id)

        await redis_client.hset(user_key, mapping={
            "credits": 2,
            "source": payload or "organic",
            "ads_watched": 0,
            "stars_spent": 0,
        })

        if payload and payload.startswith("src_"):
            channel_name = payload[4:]
            await redis_client.hincrby(f"channel_stats:{channel_name}", "new_users", 1)

        elif payload and payload.startswith("ref_"):
            inviter_id = payload[4:]
            if inviter_id.isdigit() and int(inviter_id) != user_id:
                if await redis_client.exists(f"user:{inviter_id}"):
                    await redis_client.hincrby(user_key, "credits", 3)
                    await redis_client.hincrby(f"user:{inviter_id}", "credits", 3)
                    await redis_client.hincrby(f"user:{inviter_id}", "invited_count", 1)
                    await message.answer("🎉 通过好友邀请加入，双方额外获赠 **+3 次** 免费额度！", parse_mode="Markdown")
                    try:
                        await bot.send_message(
                            chat_id=int(inviter_id),
                            text="🎊 你的好友已通过邀请链接加入，**+3 次** 免费解析额度已到账！",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        pass

    credits = await redis_client.hget(user_key, "credits") or 0
    invite_link = quote(f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}")
    share_text = quote("免费提取 TikTok / X / Facebook 无水印视频并生成 AI 摘要！")
    share_url = f"https://t.me/share/url?url={invite_link}&text={share_text}"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📺 打开算力中心（看广告领次数 / 充值）", web_app=WebAppInfo(url=WEBAPP_URL))],
        [InlineKeyboardButton(text="🎁 邀请好友（双方各得 +3 次）", url=share_url)],
    ])

    await message.answer(
        f"👋 欢迎使用 **TikTok / X / Facebook 无水印下载 + AI 摘要助手**！\n\n"
        f"直接发送视频链接给我，自动提取无水印原片并提炼核心要点。\n"
        f"⚡ 当前剩余额度：**{credits} 次**",
        reply_markup=kb,
        parse_mode="Markdown",
    )


# ==========================================
# 3b. 快捷指令：/credits 余额卡片、/invite 专属邀请卡片（配合 BotFather 菜单）
# ==========================================
@router.message(Command("credits"))
async def cmd_credits(message: Message, command: CommandObject):
    user_id = message.from_user.id
    user_key = f"user:{user_id}"
    credits = int(await redis_client.hget(user_key, "credits") or 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡ 打开算力中心", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    await message.answer(
        f"💎 你的当前剩余额度：**{credits} 次**\n\n"
        f"点击下方按钮观看激励广告免费领次数，或充值算力包：",
        reply_markup=kb,
        parse_mode="Markdown",
    )


@router.message(Command("invite"))
async def cmd_invite(message: Message, command: CommandObject):
    user_id = message.from_user.id
    invite_link = quote(f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}")
    share_text = quote("推荐一个超好用的社媒无水印下载 + AI 摘要机器人！")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎁 一键转发给好友（双方各得 +3 次）", url=f"https://t.me/share/url?url={invite_link}&text={share_text}")]
    ])
    await message.answer(
        "🎉 你的**专属邀请通道**：点击下方按钮一键转发给好友，\n"
        "好友加入后双方各得 **+3 次** 免费解析额度！",
        reply_markup=kb,
        parse_mode="Markdown",
    )


# ==========================================
# 4. 私聊视频解析（新版：AI 摘要改为按需点击生成）
#    - 解析视频消耗 1 次额度
#    - 文案存入 Redis (summary_cache:{id}, 2h)，视频下方给“生成 AI 摘要”按钮
#    - 点击按钮再消耗 1 次额度，不点则不花 AI 成本
# ==========================================
@router.message(F.text.regexp(URL_PATTERN))
async def handle_video_link(message: Message):
    match = URL_PATTERN.search(message.text)
    target_url = match.group(1)
    user_id = message.from_user.id
    user_key = f"user:{user_id}"

    if not await redis_client.exists(user_key):
        await redis_client.sadd("all_users", user_id)
        await redis_client.sadd(f"new_users:{get_today_str()}", user_id)
        await redis_client.hset(user_key, mapping={"credits": 2, "source": "organic"})

    credits = int(await redis_client.hget(user_key, "credits") or 0)
    if credits <= 0:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📺 看 15 秒广告免费领 +1 次 / 充值", web_app=WebAppInfo(url=WEBAPP_URL))]
        ])
        await message.answer("⚠️ 你的免费额度已用完，点击下方按钮观看激励广告或充值算力包：", reply_markup=kb)
        return

    # 立即发送“正在上传视频”动态状态，降低等待焦虑
    await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO)
    status_msg = await message.answer("⏳ 正在解析无水印视频...")

    try:
        parsed = await parse_social_video(target_url)
        video_url = parsed["video_url"]
        platform = parsed["platform"]

        if not video_url:
            await status_msg.edit_text(f"❌ 未能提取到 {platform} 视频直链，请确认该视频为公开状态（非私密群组或好友可见）。")
            return

        new_credits = await redis_client.hincrby(user_key, "credits", -1)

        # 缓存文案供“按需生成 AI 摘要”使用（不自动调用 AI，省额度也省大模型成本）
        raw_text = parsed.get("text", "") or ""
        buttons = []
        if len(raw_text.strip()) >= 15:
            cache_id = uuid.uuid4().hex[:10]
            await redis_client.setex(f"summary_cache:{cache_id}", 7200, raw_text)
            buttons.append([
                InlineKeyboardButton(
                    text="✨ 生成 AI 多语言摘要（消耗 1 额度）",
                    callback_data=f"gen_sum:{cache_id}",
                )
            ])
        reply_kb = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None

        # 发送无水印视频
        try:
            await message.answer_video(
                video=video_url,
                caption=f"✅ **{platform}** 无水印视频已提取（剩余额度：{new_credits} 次）",
                reply_markup=reply_kb,
                parse_mode="Markdown",
            )
        except Exception:
            fallback_buttons = [[InlineKeyboardButton(text="📥 视频较大，点击高速下载高清原片", url=video_url)]]
            if buttons:
                fallback_buttons.extend(buttons)
            await message.answer(
                f"⚠️ {platform} 视频文件较大，请点击下方按钮直接保存：",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=fallback_buttons),
            )

        await status_msg.delete()
    except Exception:
        await status_msg.edit_text("⚠️ 主备解析节点暂时繁忙，请稍后重试（本次未扣除额度）。")


# ==========================================
# 5. 按需点击按钮触发 AI 摘要回调（核心省钱逻辑）
# ==========================================
@router.callback_query(F.data.startswith("gen_sum:"))
async def on_generate_summary_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    user_key = f"user:{user_id}"
    lang_code = callback.from_user.language_code or "en"
    cache_id = callback.data.split(":", 1)[1]

    # 1) 检查 Redis 中缓存的文案是否还在
    raw_text = await redis_client.get(f"summary_cache:{cache_id}")
    if not raw_text:
        await callback.answer("⏰ 该视频的文本缓存已过期，请重新发送链接提取。", show_alert=True)
        return

    # 2) 检查用户剩余额度
    credits = int(await redis_client.hget(user_key, "credits") or 0)
    if credits <= 0:
        await callback.answer("⚠️ 额度不足！请先看广告或充值后再生成 AI 摘要。", show_alert=True)
        return

    # 3) 立即响应按钮点击，并移除原消息上的按钮（防止连点重复扣费）
    await callback.answer("🤖 AI 正在提炼核心要点...")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # 4) 扣减 1 次额度并调用 AI
    new_credits = await redis_client.hincrby(user_key, "credits", -1)
    try:
        summary = await generate_smart_summary(
            raw_text=raw_text,
            user_lang_code=lang_code,
            url_hash="",
        )
        invite_link = quote(f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}")
        share_text = quote("推荐一个超好用的社媒无水印下载 + AI 摘要机器人！")
        footer_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 转发给好友（双方各得 +3 次）", url=f"https://t.me/share/url?url={invite_link}&text={share_text}")]
        ])
        await callback.message.reply(
            f"📝 AI 核心摘要\n\n{summary}\n\n🤖 由 @{BOT_USERNAME} 自动提炼\n\n💎 当前剩余额度：{new_credits} 次",
            reply_markup=footer_kb,
            parse_mode="Markdown",
        )
        # 刷新上方原视频消息的说明文字与按钮（保留缓存至 2h TTL，按钮可再次点击换语言/重试）
        try:
            new_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✨ 生成 AI 多语言摘要（消耗 1 次）", callback_data=f"gen_sum:{cache_id}")],
                [InlineKeyboardButton(text="⚡ 打开算力中心", web_app=WebAppInfo(url=WEBAPP_URL))]
            ])
            await callback.message.edit_caption(
                caption=f"✅ 无水印视频已提取（当前剩余额度：{new_credits} 次）",
                reply_markup=new_kb,
            )
        except Exception:
            pass
    except Exception:
        # 大模型调用失败，退还 1 次额度
        await redis_client.hincrby(user_key, "credits", 1)
        await callback.message.reply("⚠️ AI 摘要服务暂时繁忙，已退还您的 1 次额度。")

        # 恢复按钮，用户可直接重新点击重试
        try:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✨ 生成 AI 多语言摘要（消耗 1 额度）", callback_data=f"gen_sum:{cache_id}")],
                [InlineKeyboardButton(text="⚡ 领免费额度 / 分享好友", web_app=WebAppInfo(url=WEBAPP_URL))]
            ])
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass


# ==========================================
# 6. 群组内联传播：Inline Mode (@Bot 链接)
# ==========================================
@router.inline_query()
async def handle_inline_query(inline_query: InlineQuery):
    query_text = inline_query.query.strip()
    user_id = inline_query.from_user.id
    lang_code = inline_query.from_user.language_code or "en"
    match = URL_PATTERN.search(query_text)
    if not match:
        await inline_query.answer(
            results=[
                InlineQueryResultArticle(
                    id="help_tip",
                    title="粘贴 TikTok / X / Facebook 视频链接",
                    description="直接在当前群聊发送无水印高清视频 + AI 摘要卡片",
                    input_message_content=InputTextMessageContent(
                        message_text=f"🤖 我正在使用 @{BOT_USERNAME} 提取社媒无水印视频并生成 AI 摘要！"
                    ),
                )
            ],
            cache_time=5,
            is_personal=True,
        )
        return
    target_url = match.group(1)
    result_id = hashlib.md5(target_url.encode()).hexdigest()
    credits = int(await redis_client.hget(f"user:{user_id}", "credits") or 0)
    if credits <= 0:
        await inline_query.answer(
            results=[],
            switch_pm_text="⚠️ 额度不足，点击前往免费领取次数 ->",
            switch_pm_parameter="inline_no_credits",
            cache_time=1,
            is_personal=True,
        )
        return
    try:
        parsed = await parse_social_video(target_url)
        video_url = parsed.get("video_url")
        if not video_url:
            return
        summary = await generate_smart_summary(
            raw_text=parsed.get("text", ""),
            user_lang_code=lang_code,
            url_hash=parsed.get("url_hash", ""),
        )
        await redis_client.hincrby(f"user:{user_id}", "credits", -1)
        viral_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚡ 我也要免费去水印 & AI 摘要", url=f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}")]])
        video_result = InlineQueryResultVideo(
            id=result_id,
            video_url=video_url,
            mime_type="video/mp4",
            thumbnail_url=parsed.get("cover_url") or "telegram.org",
            title=f"✅ 点击发送：{parsed['platform']} 无水印视频 + AI 摘要",
            description=summary[:80] + "...",
            caption=f"{summary}\n\n🤖 由 @{BOT_USERNAME} 自动提炼",
            parse_mode="Markdown",
            reply_markup=viral_kb,
        )
        await inline_query.answer(results=[video_result], cache_time=300, is_personal=False)
    except Exception:
        await inline_query.answer(
            results=[],
            switch_pm_text="❌ 解析超时，点击进入私聊模式重试 ->",
            switch_pm_parameter="inline_fallback",
            cache_time=1,
        )


# ==========================================
# 7. Telegram Stars 支付回调
# ==========================================
@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message):
    payment = message.successful_payment
    charge_id = payment.telegram_payment_charge_id
    if await redis_client.sismember("processed_charges", charge_id):
        return
    await redis_client.sadd("processed_charges", charge_id)
    _, user_id_str, plan_id = payment.invoice_payload.split(":")
    user_id = int(user_id_str)
    plan = PLANS.get(plan_id)
    if plan:
        new_credits = await redis_client.hincrby(f"user:{user_id}", "credits", plan["credits"])
    await redis_client.hincrby(f"user:{user_id}", "stars_spent", plan["stars"])
    await redis_client.incrby("stats:total_stars", plan["stars"])
    await record_channel_conversion(user_id, "stars_spent", plan["stars"])
    await message.answer(
        f"✅ 支付成功！已为您充值 {plan['credits']} 次 解析额度（当前总余额：{new_credits} 次）。",
        parse_mode="Markdown",
    )


# ==========================================
# 8. FastAPI 生命周期（初始化并回收连接池）与路由
# ==========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    get_http_client()  # 启动时预热全局 HTTP 连接池
    yield
    await close_http_client()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update_data = await request.json()
    update = Update.model_validate(update_data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


@app.get("/api/user/balance")
async def get_balance(x_telegram_init_data: str = Header(default="")):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = user["id"]
    credits = int(await redis_client.hget(f"user:{user_id}", "credits") or 0)
    return {"credits": credits}


class CreateInvoiceReq(BaseModel):
    plan_id: str


@app.post("/api/payment/create-invoice")
async def create_invoice(req: CreateInvoiceReq, x_telegram_init_data: str = Header(default="")):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = user["id"]
    plan = PLANS.get(req.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Invalid plan_id")
    invoice_url = await bot.create_invoice_link(
        title=plan["title"],
        description="支持 TikTok / X / Facebook 无水印下载与 AI 摘要，永久有效",
        payload=f"plan:{user_id}:{req.plan_id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=plan["title"], amount=plan["stars"])],
    )
    return {"invoice_url": invoice_url}


@app.get("/api/adsgram/reward")
async def adsgram_reward_callback(userid: int = Query(...)):
    user_key = f"user:{userid}"
    if await redis_client.exists(user_key):
        await redis_client.hincrby(user_key, "credits", 1)
    await redis_client.hincrby(user_key, "ads_watched", 1)
    await redis_client.incr("stats:total_ads")
    await record_channel_conversion(userid, "ads_watched", 1)
    return {"ok": True}


@app.get("/")
@app.get("/health")
async def health_check():
    return {"status": "ok"}


if __name__ == "__main__":
    port = int(os.getenv("PORT", 9000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
