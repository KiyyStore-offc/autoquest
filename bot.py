"""
Bum Stoze - Discord Quest Auto-Completer
"""

import os
import asyncio
import threading
from datetime import datetime

import discord
from discord import Intents, app_commands
from discord.ext import commands

import database
from database import (
    set_manually_stopped,
    get_account_by_requester,
    get_accounts_for_resume,
    remove_account,
    remove_account_by_requester,
    get_setting,
    set_setting,
)
from worker import (
    start_worker,
    stop_worker,
    get_worker,
    get_all_workers,
    is_completable,
    is_completed,
    WorkerAPI,
    fetch_latest_build_number,
)

BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()

def _parse_guild_id(raw: str, fallback: int) -> int:
    import re
    raw = raw.strip()
    m = re.search(r'\d{17,20}', raw)
    if m:
        return int(m.group())
    return fallback

GUILD_ID = _parse_guild_id(os.environ.get("DISCORD_GUILD_ID", ""), 1424613516400394252)
OWNER_ID = _parse_guild_id(os.environ.get("OWNER_ID", ""), 0)
ALLOWED_GUILD = discord.Object(id=GUILD_ID)

BLUE  = 0x00BFFF

# Animated custom emojis


_QUEST_GIF   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quest.gif")

intents = Intents.default()
intents.message_content = True
intents.members = True
intents.reactions = True
bot = commands.Bot(command_prefix=".", intents=intents, help_command=None)


# ── Quest log channel ────────────────────────────────────────────────────────

def _quest_log_setting_key(guild_id: int | None = None) -> str:
    return f"quest_log_channel_id_{guild_id or GUILD_ID}"


def _get_quest_log_channel_id(guild_id: int | None = None) -> int | None:
    raw = get_setting(_quest_log_setting_key(guild_id))
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


async def _get_quest_log_channel(guild_id: int | None = None):
    channel_id = _get_quest_log_channel_id(guild_id)
    if not channel_id:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            return None
    return channel


# ── Owner / bot admin access ─────────────────────────────────────────────────

def _clone_admin_setting_key(guild_id: int | None = None) -> str:
    return f"clone_admin_ids_{guild_id or GUILD_ID}"


def _get_clone_admin_ids(guild_id: int | None = None) -> set[int]:
    raw = get_setting(_clone_admin_setting_key(guild_id)) or ""
    import re as _re
    return {int(x) for x in _re.findall(r"\d{17,20}", str(raw))}


def _save_clone_admin_ids(ids: set[int], guild_id: int | None = None) -> None:
    value = ",".join(str(x) for x in sorted(ids))
    set_setting(_clone_admin_setting_key(guild_id), value)


def _is_root_owner(user: discord.abc.User) -> bool:
    return bool(OWNER_ID and getattr(user, "id", 0) == OWNER_ID)


def _is_bot_admin(user: discord.abc.User, guild_id: int | None = None) -> bool:
    uid = getattr(user, "id", 0)
    if not uid:
        return False
    if OWNER_ID and uid == OWNER_ID:
        return True
    return uid in _get_clone_admin_ids(guild_id)



# ── Helpers ───────────────────────────────────────────────────────────────────


async def _safe_respond(interaction: discord.Interaction, **kwargs):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)
    except discord.errors.HTTPException as e:
        if e.code == 40060:
            pass
        else:
            raise


# ── Quest panel embed ────────────────────────────────────────────────────────

def _build_quest_panel(username: str, user: discord.User | discord.Member, running: bool) -> discord.Embed:
    embed = discord.Embed(title="♟ Kyrus Quest Bot", color=BLUE)
    embed.add_field(
        name="farm discord quests · session runs `5s`",
        value="use `/stat` to check progress",
        inline=True,
    )
    if user.avatar:
        embed.set_thumbnail(url=user.avatar.url)
    embed.add_field(name="\u200b", value="\u200b", inline=False)
    if running:
        embed.add_field(
            name="⚡ **session running** — farming quests",
            value="use **Stop** in menu to end · check DMs for live status",
            inline=False,
        )
    else:
        embed.add_field(
            name="♥ **token linked** — ready to start",
            value="click start to begin your session",
            inline=False,
        )
    embed.add_field(
        name="want to use a different token?",
        value="your token = safe with us",
        inline=False,
    )
    embed.set_footer(text=f"Yêu cầu bởi {username}")
    return embed


# ── Token Modal ───────────────────────────────────────────────────────────────

class TokenModal(discord.ui.Modal):
    def __init__(self, mode: str = "add"):
        title = "🔑 Đổi Token Discord" if mode == "change" else "🔑 Nhập Discord Token"
        super().__init__(title=title)
        self.mode = mode
        self.token_input = discord.ui.TextInput(
            label="Discord Token",
            style=discord.TextStyle.paragraph,
            required=True,
            min_length=50,
            max_length=200,
        )
        self.add_item(self.token_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        token = self.token_input.value.strip()
        requester_id = str(interaction.user.id)

        account = database.add_account(token, requester_id=requester_id)
        if not account:
            await interaction.followup.send(
                "❌ Token không hợp lệ! Kiểm tra lại token Discord của bạn.",
                ephemeral=True,
            )
            return

        username = account.get("username") or "User"
        user_id = account.get("user_id")

        if self.mode == "change":
            stop_worker(user_id)

        set_manually_stopped(user_id, False)
        embed = _build_quest_panel(username, interaction.user, running=False)
        view = QuestView(requester_id, user_id, username, token)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


# ── Quest View (Start button) ─────────────────────────────────────────────────

class QuestView(discord.ui.View):
    def __init__(self, requester_id: str, user_id: str, username: str, token: str):
        super().__init__(timeout=None)
        self.requester_id = requester_id
        self.user_id = user_id
        self.username = username
        self.token = token

    @discord.ui.button(label="🔄 Change Token", style=discord.ButtonStyle.secondary, row=0)
    async def change_token(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) != self.requester_id:
            await interaction.response.send_message("❌ Không phải panel của bạn!", ephemeral=True)
            return
        await interaction.response.send_modal(TokenModal(mode="change"))

    @discord.ui.button(label="▶ Start Session", style=discord.ButtonStyle.primary, emoji="🚀", row=0)
    async def start_session(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) != self.requester_id:
            await interaction.response.send_message("❌ Không phải tài khoản của bạn!", ephemeral=True)
            return
        if get_worker(self.user_id):
            await interaction.response.send_message(
                f"⚠️ `{self.username}` đang chạy rồi! Dùng nút Stop trong menu để dừng.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        def _fetch_actionable():
            try:
                build = fetch_latest_build_number()
                api = WorkerAPI(self.token, build)
                r = api.get("/quests/@me")
                api.close()
                if r.status_code == 200:
                    data = r.json()
                    qs = data.get("quests", []) if isinstance(data, dict) else data
                    return [q for q in qs if is_completable(q) and not is_completed(q)]
                if r.status_code in (401, 403):
                    return "DEAD_TOKEN"
                return None
            except Exception:
                return None

        loop = asyncio.get_event_loop()
        actionable = await loop.run_in_executor(None, _fetch_actionable)

        if actionable == "DEAD_TOKEN":
            embed = discord.Embed(
                title="⚠️ Token không còn hoạt động",
                description=(
                    "❌ Token của bạn đã hết hạn hoặc bị thu hồi.\n\n"
                    "Nhấn **🔄 Change Token** ở trên để nhập token mới."
                ),
                color=0xFF5555,
            )
            embed.set_footer(text=f"Kyrus Bot  •  {self.username}")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        if actionable is not None and len(actionable) == 0:
            embed = discord.Embed(
                title="🌸 Không có nhiệm vụ nào",
                description=(
                    "✅ Tất cả Discord Quest đã hoàn thành rồi!\n\n"
                    "Quay lại khi Discord phát hành quest mới nhé 🎯"
                ),
                color=0x57F287,
            )
            embed.set_footer(text=f"💙 Kyrus Bot  •  {self.username}")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        set_manually_stopped(self.user_id, False)
        avatar_url = str(interaction.user.avatar.url) if interaction.user.avatar else None
        rid = str(interaction.user.id)

        # Quest log dùng kênh riêng do /setlog hoặc .stl cấu hình.
        log_channel_id = _get_quest_log_channel_id(interaction.guild_id)
        status_msg = None
        if log_channel_id:
            try:
                ch = await _get_quest_log_channel(interaction.guild_id)
                if ch is not None:
                    init_embed = discord.Embed(
                        title="🚀 Kyrus Bot — Đang khởi động...",
                        description="⏳ Đang kết nối và tải danh sách quest...",
                        color=0x00BFFF,
                    )
                    init_embed.set_footer(text=f"💙 Kyrus Bot  •  {self.username}")
                    if avatar_url:
                        init_embed.set_thumbnail(url=avatar_url)
                    status_msg = await ch.send(content=f"<@{rid}>", embed=init_embed)
            except Exception as e:
                print(f"[Bot] Lỗi tạo quest log msg: {e}", flush=True)
        else:
            print("[QuestLog] Chưa đặt kênh log. Dùng /setlog hoặc .stl <channel_id>.", flush=True)

        threading.Thread(
            target=start_worker,
            args=(
                self.token,
                self.user_id,
                self.username,
                5,
                True,
                bot,
                log_channel_id,
                rid,
                avatar_url,
            ),
            kwargs={
                "on_complete_callback": None,
                "pre_channel_msg": status_msg,
            },
            daemon=True,
        ).start()

        button.disabled = True
        button.label = "✅ Running..."
        embed = _build_quest_panel(self.username, interaction.user, running=True)
        await interaction.edit_original_response(embed=embed, view=self)


# ── Account List View ─────────────────────────────────────────────────────────


# ── Way Guide ──────────────────────────────────────────────────────────────────


# ── Live Progress Embed ───────────────────────────────────────────────────────

def _build_live_progress_embed(workers: dict) -> discord.Embed:
    embed = discord.Embed(title="💙 Tiến độ Quest — Thời gian thực", color=BLUE, timestamp=datetime.utcnow())
    if not workers:
        embed.description = "⚠️ Không có tài khoản nào đang chạy."
        return embed

    total_running = total_waiting = total_done = 0

    for uid, w in workers.items():
        quest_map = getattr(w, "_quest_map", {})
        if not quest_map:
            embed.add_field(name=f"👤 {w.username}", value="🔄 Đang khởi động...", inline=False)
            continue

        done = sum(1 for v in quest_map.values() if v["status"] == "done")
        total = len(quest_map)
        total_done += done

        lines = []
        for info in quest_map.values():
            st = info["status"]
            name = info["name"]
            sd = info.get("seconds_done", 0)
            sn = info.get("seconds_needed", 0)

            if st == "done":
                continue
            elif st == "running":
                total_running += 1
                if sn > 0:
                    pct = min(sd / sn, 1.0)
                    filled = int(pct * 10)
                    bar = "█" * filled + "░" * (10 - filled)
                    t_str = f"{int(sd // 60)}/{int(sn // 60)} min" if sn >= 60 else f"{int(sd)}/{int(sn)}s"
                    lines.append(f"⚡ **{name}**\n`{bar}` {pct*100:.0f}% · {t_str}")
                else:
                    lines.append(f"⚡ **{name}** · đang chạy...")
            else:
                total_waiting += 1
                lines.append(f"⏳ {name}")

        header = f"✅ {done}/{total} xong"
        if not lines:
            lines = ["🎉 Tất cả quest hoàn thành!"]

        embed.add_field(name=f"👤 {w.username}  —  {header}", value="\n".join(lines[:6]), inline=False)

    embed.set_footer(text=f"Kyrus Bot  •  ⚡{total_running} chạy  ⏳{total_waiting} chờ  ✅{total_done} xong")
    return embed




# ── /menu Buttons & Subviews ─────────────────────────────────────────────────

class MenuActionButton(discord.ui.Button):
    def __init__(self, action: str):
        self.action = action

        config = {
            "quest": {
                "label": "Quest",
                "emoji": "🚀",
                "style": discord.ButtonStyle.success,
                "custom_id": "menuquest_quest",
            },
            "stat": {
                "label": "Stat",
                "emoji": "📊",
                "style": discord.ButtonStyle.primary,
                "custom_id": "menuquest_stat",
            },
            "stop": {
                "label": "Stop",
                "emoji": "⏹️",
                "style": discord.ButtonStyle.danger,
                "custom_id": "menuquest_stop",
            },
        }[action]

        super().__init__(
            label=config["label"],
            emoji=config["emoji"],
            style=config["style"],
            custom_id=config["custom_id"],
        )

    async def callback(self, interaction: discord.Interaction):
        requester_id = str(interaction.user.id)
        member = interaction.user

        # QUEST ─────────────────────────────────────────────────────────────
        if self.action == "quest":
            existing = get_account_by_requester(requester_id)

            if not existing or not existing.get("token"):
                await interaction.response.send_modal(TokenModal(mode="add"))
                return

            await interaction.response.defer(ephemeral=True)

            username = existing.get("username") or "User"
            user_id = existing.get("user_id")
            running = bool(get_worker(user_id))
            embed = _build_quest_panel(username, interaction.user, running)
            view = QuestView(requester_id, user_id, username, existing["token"])
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            return

        # STAT ──────────────────────────────────────────────────────────────
        if self.action == "stat":
            await interaction.response.defer(ephemeral=True)
            workers = get_all_workers()
            embed = _build_live_progress_embed(workers)
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # STOP ──────────────────────────────────────────────────────────────
        if self.action == "stop":
            await interaction.response.defer(ephemeral=True)

            acc = get_account_by_requester(requester_id)
            target_uid = acc.get("user_id") if acc else requester_id
            workers = get_all_workers()
            filtered = {uid: w for uid, w in workers.items() if uid == target_uid}

            if not filtered:
                await interaction.followup.send(
                    "⚠️ Tài khoản của bạn không đang chạy quest.",
                    ephemeral=True,
                )
                return

            stopped = []
            for uid in list(filtered.keys()):
                w = workers.get(uid)
                if w:
                    stopped.append(w.username)
                    stop_worker(uid)
                    set_manually_stopped(uid, True)

            embed = discord.Embed(
                title="⏹ Đã dừng session",
                description=(
                    f"✅ Đã dừng: **{', '.join(stopped)}**\n"
                    "*Sẽ không tự chạy lại khi bot restart.*"
                ),
                color=BLUE,
            )

            try:
                ch = await _get_quest_log_channel(interaction.guild_id)
                if ch is not None:
                    await ch.send(content=f"{interaction.user.mention}", embed=embed)
                else:
                    await interaction.followup.send(embed=embed, ephemeral=True)
            except Exception:
                await interaction.followup.send(embed=embed, ephemeral=True)


class MenuView(discord.ui.LayoutView):
    """Components V2 MENUQUEST với 3 nút Quest / Stat / Stop."""

    def __init__(self):
        super().__init__(timeout=None)

        container = discord.ui.Container(accent_colour=BLUE)
        container.add_item(discord.ui.TextDisplay(
            "## Bum Stoze- Auto quest\n"
            "Chọn chức năng bên dưới."
        ))

        if os.path.exists(_QUEST_GIF):
            gallery = discord.ui.MediaGallery()
            gallery.add_item(
                media="attachment://quest.gif",
                description="Bum Stoze- Auto quest",
            )
            container.add_item(gallery)

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(
            MenuActionButton("quest"),
            MenuActionButton("stat"),
            MenuActionButton("stop"),
        ))
        container.add_item(discord.ui.TextDisplay("-# by Tung and Hieu"))
        self.add_item(container)


# ── Menu helpers ──────────────────────────────────────────────────────────────

async def _send_menu_to_channel(target_channel):
    """Gửi MENUQUEST một lần vào đúng kênh được truyền vào.

    Không sticky, không xóa menu cũ, không tự gửi lại và không dùng DISCORD_CHANNEL_ID.
    """
    if target_channel is None:
        return False, "no_channel"
    try:
        if os.path.exists(_QUEST_GIF):
            file = discord.File(_QUEST_GIF, filename="quest.gif")
            await target_channel.send(view=MenuView(), file=file)
        else:
            await target_channel.send(view=MenuView())
        return True, None
    except discord.Forbidden:
        return False, "403"
    except Exception as e:
        print(f"[Menu] Lỗi gửi MENUQUEST: {e}", flush=True)
        return False, "other"


# ── Welcome / Goodbye / DM Setup (Setup Chào Mừng / Tạm Biệt) ─────────────────
# DB keys (theo guild_id):
#   welcome_msg_{guild_id}          — nội dung tin chào mừng
#   goodbye_msg_{guild_id}          — nội dung tin tạm biệt
#   dm_join_msg_{guild_id}          — nội dung DM khi join
#   welcome_channel_id_{guild_id}   — kênh gửi chào mừng/tạm biệt
#   welcome_color_{guild_id}        — màu hex embed
#   welcome_media_url_{guild_id}    — url ảnh/gif/video kèm embed
#   welcome_autorole_id_{guild_id}  — role tự động gắn khi join


# ── Reset Token (độc lập, không còn phụ thuộc Menubaove) ─────────────────────

def _normalize_reset_user_id(raw: str) -> str | None:
    uid = (raw or "").strip().strip("<@!>")
    return uid if uid.isdigit() else None


async def _reset_token_for_user_id(raw_user_id: str) -> tuple[bool, str]:
    uid = _normalize_reset_user_id(raw_user_id)
    if not uid:
        return False, "❌ User ID không hợp lệ. Hãy nhập Discord User ID dạng số."

    # Lấy account trước khi xóa để biết worker Discord-account nào cần dừng.
    existing = await asyncio.to_thread(get_account_by_requester, uid)
    worker_uid = str(existing.get("user_id")) if existing and existing.get("user_id") else uid

    removed = await asyncio.to_thread(remove_account_by_requester, uid)
    if not removed:
        removed = await asyncio.to_thread(remove_account, uid)

    # Dừng worker nếu token đó đang chạy quest.
    try:
        stop_worker(worker_uid)
    except Exception:
        pass

    if removed:
        return True, f"✅ Đã reset/xóa token của user ID `{uid}`."
    return False, f"⚠️ Không tìm thấy token đã lưu cho user ID `{uid}`."


def _parse_reset_user_ids(raw: str) -> list[str]:
    """Tách nhiều Discord User ID từ newline, dấu phẩy hoặc khoảng trắng."""
    import re

    ids = []
    seen = set()
    for uid in re.findall(r"\d{5,25}", raw or ""):
        if uid not in seen:
            seen.add(uid)
            ids.append(uid)
    return ids


async def _reset_many_user_ids(raw: str) -> tuple[list[str], int, int]:
    user_ids = _parse_reset_user_ids(raw)
    if not user_ids:
        return ["❌ Không tìm thấy User ID hợp lệ."], 0, 0

    # Tránh một lần submit quá lớn làm nghẽn worker/database.
    user_ids = user_ids[:50]
    lines = []
    success = 0
    missing = 0

    for uid in user_ids:
        ok, message = await _reset_token_for_user_id(uid)
        lines.append(message)
        if ok:
            success += 1
        else:
            missing += 1

    return lines, success, missing


class ResetTokenModal(discord.ui.Modal, title="Reset Token"):
    user_ids = discord.ui.TextInput(
        label="Discord User IDs",
        placeholder="Mỗi ID một dòng, hoặc cách nhau bằng dấu phẩy / khoảng trắng",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=4000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild or not _is_bot_admin(interaction.user, interaction.guild.id if interaction.guild else None):
            await interaction.response.send_message(
                "❌ Chỉ OWNER hoặc admin đã được OWNER cấp quyền mới dùng được chức năng này.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        lines, success, missing = await _reset_many_user_ids(str(self.user_ids.value))

        header = f"✅ Đã reset: **{success}** • Không tìm thấy/không reset: **{missing}**"
        body = "\n".join(lines)

        # Discord giới hạn message, nên cắt phần chi tiết nếu danh sách dài.
        if len(body) > 1800:
            body = body[:1800] + "\n… (đã rút gọn kết quả)"

        await interaction.followup.send(
            f"{header}\n\n{body}",
            ephemeral=True,
        )


@bot.tree.command(name="resettoken", description="Mở form reset token cho nhiều Discord User ID (OWNER/Admin only)")
async def resettoken_slash(interaction: discord.Interaction):
    if not interaction.guild or not _is_bot_admin(interaction.user, interaction.guild.id if interaction.guild else None):
        await interaction.response.send_message(
            "❌ Chỉ OWNER hoặc admin đã được OWNER cấp quyền mới dùng được lệnh này.",
            ephemeral=True,
        )
        return

    await interaction.response.send_modal(ResetTokenModal())


@bot.command(name="rstk")
async def resettoken_prefix(ctx: commands.Context, *, user_ids: str | None = None):
    if not isinstance(ctx.author, discord.Member) or not _is_bot_admin(ctx.author, ctx.guild.id if ctx.guild else None):
        await ctx.send("❌ Chỉ OWNER hoặc admin đã được OWNER cấp quyền mới dùng được lệnh này.")
        return

    if not user_ids:
        await ctx.send(
            f"❌ Prefix không mở Modal trực tiếp. Dùng `/{'resettoken'}` để mở form, "
            f"hoặc `{bot.command_prefix}rstk <id1> <id2> ...`"
        )
        return

    lines, success, missing = await _reset_many_user_ids(user_ids)
    body = "\n".join(lines)
    if len(body) > 1800:
        body = body[:1800] + "\n… (đã rút gọn kết quả)"

    await ctx.send(
        f"✅ Đã reset: **{success}** • Không tìm thấy/không reset: **{missing}**\n\n{body}"
    )


# ── Add clone admin commands ──────────────────────────────────────────────────

@bot.tree.command(name="addclone", description="Cấp quyền admin bot cho một người (OWNER only)")
@app_commands.describe(user="Người được cấp quyền dùng lệnh quản trị của bot")
async def addclone_slash(interaction: discord.Interaction, user: discord.Member):
    if interaction.guild is None:
        await interaction.response.send_message("❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
        return
    if not _is_root_owner(interaction.user):
        await interaction.response.send_message("❌ Chỉ OWNER_ID trong `.env` mới được dùng `/addclone`.", ephemeral=True)
        return

    if user.id == OWNER_ID:
        await interaction.response.send_message("ℹ️ Người này đã là OWNER gốc.", ephemeral=True)
        return

    admins = _get_clone_admin_ids(interaction.guild.id)
    if user.id in admins:
        await interaction.response.send_message(f"ℹ️ {user.mention} đã có quyền admin bot rồi.", ephemeral=True)
        return

    admins.add(user.id)
    _save_clone_admin_ids(admins, interaction.guild.id)
    await interaction.response.send_message(
        f"✅ Đã thêm {user.mention} làm **admin bot**.\n"
        "Người này giờ dùng được `/menuquest`, `/setlog`, `/resettoken` và các prefix tương ứng.",
        ephemeral=True,
    )


@bot.command(name="adcl")
async def addclone_prefix(ctx: commands.Context, user_id: str | None = None):
    """.adcl <user_id> — OWNER gốc cấp quyền admin bot."""
    if ctx.guild is None:
        await ctx.send("❌ Lệnh này chỉ dùng trong server.")
        return
    if not _is_root_owner(ctx.author):
        await ctx.send("❌ Chỉ OWNER_ID trong `.env` mới được dùng `.adcl`.")
        return
    if not user_id:
        await ctx.send("❌ Dùng: `.adcl <user_id>` hoặc `.adcl @user`")
        return

    import re as _re
    match = _re.search(r"\d{17,20}", user_id)
    if not match:
        await ctx.send("❌ User ID không hợp lệ.")
        return

    uid = int(match.group())
    if uid == OWNER_ID:
        await ctx.send("ℹ️ ID này đã là OWNER gốc.")
        return

    member = ctx.guild.get_member(uid)
    if member is None:
        try:
            member = await ctx.guild.fetch_member(uid)
        except Exception:
            member = None
    if member is None:
        await ctx.send("❌ Không tìm thấy user này trong server hiện tại.")
        return

    admins = _get_clone_admin_ids(ctx.guild.id)
    if uid in admins:
        await ctx.send(f"ℹ️ {member.mention} đã có quyền admin bot rồi.")
        return

    admins.add(uid)
    _save_clone_admin_ids(admins, ctx.guild.id)
    await ctx.send(
        f"✅ Đã thêm {member.mention} làm **admin bot**. "
        "Người này giờ dùng được `.mq`, `.stl`, `.rstk` và các slash tương ứng."
    )


# ── Quest log channel commands ───────────────────────────────────────────────

@bot.tree.command(name="setlog", description="Chọn kênh nhận log Quest (OWNER/Admin)")
@app_commands.describe(channel="Kênh text sẽ nhận trạng thái và kết quả Quest")
async def setlog_slash(interaction: discord.Interaction, channel: discord.TextChannel):
    if not isinstance(interaction.user, discord.Member) or not _is_bot_admin(interaction.user, interaction.guild.id if interaction.guild else None):
        await interaction.response.send_message("❌ Chỉ **OWNER hoặc admin đã được OWNER cấp quyền** mới dùng được lệnh này.", ephemeral=True)
        return

    if interaction.guild is None or channel.guild.id != interaction.guild.id:
        await interaction.response.send_message("❌ Kênh log phải thuộc server hiện tại.", ephemeral=True)
        return

    me = interaction.guild.me
    if me is not None:
        perms = channel.permissions_for(me)
        if not perms.send_messages:
            await interaction.response.send_message(
                f"❌ Bot không có quyền **Send Messages** trong {channel.mention}.",
                ephemeral=True,
            )
            return

    set_setting(_quest_log_setting_key(interaction.guild.id), str(channel.id))
    await interaction.response.send_message(
        f"✅ Đã đặt **Quest Log** tại {channel.mention}.\n"
        "Từ giờ trạng thái/tiến độ/kết quả Quest sẽ gửi vào đây, tách khỏi MENUQUEST.",
        ephemeral=True,
    )


@bot.command(name="stl")
async def setlog_prefix(ctx: commands.Context, channel_id: str | None = None):
    """.stl <channel_id> — đặt kênh nhận Quest log."""
    if not isinstance(ctx.author, discord.Member) or not _is_bot_admin(ctx.author, ctx.guild.id if ctx.guild else None):
        await ctx.send("❌ Chỉ **OWNER hoặc admin đã được OWNER cấp quyền** mới dùng được lệnh này.")
        return
    if ctx.guild is None:
        await ctx.send("❌ Lệnh này chỉ dùng trong server.")
        return
    if not channel_id:
        await ctx.send("❌ Dùng: `.stl <channel_id>` hoặc `.stl #channel`")
        return

    import re as _re
    match = _re.search(r"\d{17,20}", channel_id)
    if not match:
        await ctx.send("❌ Channel ID không hợp lệ.")
        return

    cid = int(match.group())
    channel = ctx.guild.get_channel(cid)
    if channel is None:
        try:
            fetched = await bot.fetch_channel(cid)
            channel = fetched if getattr(fetched, "guild", None) and fetched.guild.id == ctx.guild.id else None
        except Exception:
            channel = None

    if not isinstance(channel, discord.TextChannel):
        await ctx.send("❌ ID này không phải text channel của server hiện tại.")
        return

    me = ctx.guild.me
    if me is not None and not channel.permissions_for(me).send_messages:
        await ctx.send(f"❌ Bot không có quyền **Send Messages** trong {channel.mention}.")
        return

    set_setting(_quest_log_setting_key(ctx.guild.id), str(channel.id))
    await ctx.send(f"✅ Quest Log → {channel.mention}")


# ── /menuquest slash command ─────────────────────────────────────────────────

@bot.tree.command(name="menuquest", description="Mở MENUQUEST (OWNER/Admin only)")
async def menuquest_slash(interaction: discord.Interaction):
    """Giữ slash /menuquest và cho .mq là alias prefix gọi cùng MENUQUEST."""
    member = interaction.user
    if not isinstance(member, discord.Member) or not _is_bot_admin(member, interaction.guild.id if interaction.guild else None):
        await interaction.response.send_message(
            "❌ Chỉ **OWNER hoặc admin đã được OWNER cấp quyền** mới dùng được lệnh này.",
            ephemeral=True,
        )
        return

    # Acknowledge interaction trước rồi gửi MENUQUEST public vào chính channel hiện tại.
    await interaction.response.defer(ephemeral=True)
    success, err_type = await _send_menu_to_channel(interaction.channel)

    if not success:
        if err_type == "403":
            await interaction.followup.send(
                "❌ Bot không có quyền gửi MENUQUEST trong kênh này. "
                "Cần `Send Messages` và `Attach Files`.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "❌ Không gửi được MENUQUEST trong kênh hiện tại. Kiểm tra quyền của bot.",
                ephemeral=True,
            )
        return

    await interaction.followup.send("✅ Đã gửi MENUQUEST.", ephemeral=True)


# ── .mq prefix command ────────────────────────────────────────────────────────

@bot.command(name="mq")
async def menuquest_prefix(ctx: commands.Context):
    """Gọi MENUQUEST bằng prefix .mq (OWNER/Admin only)."""
    if not isinstance(ctx.author, discord.Member) or not _is_bot_admin(ctx.author, ctx.guild.id if ctx.guild else None):
        await ctx.send("❌ Chỉ **OWNER hoặc admin đã được OWNER cấp quyền** mới dùng được lệnh này.")
        return

    success, err_type = await _send_menu_to_channel(ctx.channel)

    if not success:
        if err_type == "403":
            await ctx.send(
                "❌ Bot không có quyền gửi MENUQUEST trong kênh này. "
                "Cần `Send Messages` và `Attach Files`."
            )
        else:
            await ctx.send(
                "❌ Không gửi được MENUQUEST trong kênh hiện tại. Kiểm tra quyền của bot."
            )
        return

    # Prefix không có ephemeral; tránh tạo thêm tin nhắn rác.
    # Menu được gửi một lần ngay tại kênh gọi .mq.
    try:
        await ctx.message.add_reaction("✅")
    except Exception:
        pass


# ── Error handler ─────────────────────────────────────────────────────────────

@bot.tree.error
async def on_tree_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(original, discord.errors.HTTPException) and original.code == 40060:
        return
    try:
        await _safe_respond(interaction, content="❌ Đã xảy ra lỗi. Thử lại sau.", ephemeral=True)
    except Exception:
        pass
    print(f"[Error] Slash command error: {error}", flush=True)


# ── Mention auto-reply ────────────────────────────────────────────────────────

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # Mention auto-reply
    if bot.user in message.mentions and not message.mention_everyone:
        embed = discord.Embed(
            description=f"**{message.author.mention} • Bot đang hoạt động.**",
            color=0xFF4444,
        )
        embed.set_footer(text="Kyrus Bot")
        await message.channel.send(embed=embed)

    await bot.process_commands(message)


# ── /ping slash command ───────────────────────────────────────────────────────

@bot.tree.command(name="ping", description="Kiểm tra độ trễ của Kyrus Bot")
async def ping_command(interaction: discord.Interaction):
    latency_ms = round(bot.latency * 1000)
    embed = discord.Embed(
        description=f"**Pong!** `{latency_ms}ms`",
        color=0xFF4444,
    )
    embed.set_footer(text="Kyrus Bot • Ping")
    await interaction.response.send_message(embed=embed, ephemeral=False)


# ── on_ready ──────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    # Xóa guild-specific commands (tránh trùng lặp)
    try:
        bot.tree.clear_commands(guild=ALLOWED_GUILD)
        await bot.tree.sync(guild=ALLOWED_GUILD)
    except Exception:
        pass

    # Sync global để Discord cập nhật đúng danh sách slash command hiện tại.
    try:
        synced = await bot.tree.sync()
        print(f"✅ Global sync: {[c.name for c in synced]}", flush=True)
    except Exception as e:
        print(f"⚠️  Global sync lỗi: {e}", flush=True)

    print(f"✅ Kyrus Bot đăng nhập: {bot.user}", flush=True)
    log_channel_id = _get_quest_log_channel_id(GUILD_ID)
    print(f"   Guild: {GUILD_ID}  |  Owner: {OWNER_ID or 'chưa đặt'}  |  Quest Log: {log_channel_id or 'chưa đặt'}", flush=True)
    print(f"   Lệnh chính: /menuquest .mq /setlog .stl /resettoken .rstk /addclone .adcl /ping", flush=True)

    # Auto-resume accounts
    accounts = get_accounts_for_resume()
    if accounts:
        print(f"🔄 Auto-resume: {len(accounts)} tài khoản...", flush=True)
        for acc in accounts:
            token = acc.get("token")
            user_id = acc.get("user_id")
            username = acc.get("username") or user_id
            requester_id = acc.get("requester_id")
            if not token or not user_id:
                continue
            if get_worker(user_id):
                continue
            print(f"   ▶ Resuming: {username}", flush=True)
            log_channel_id = _get_quest_log_channel_id(GUILD_ID)
            threading.Thread(
                target=start_worker,
                args=(token, user_id, username, 5, True, bot, log_channel_id, requester_id, None),
                kwargs={"silent": False, "on_complete_callback": None},
                daemon=True,
            ).start()
        print("✅ Auto-resume xong.", flush=True)

    bot.add_view(MenuView())


# ── Run ───────────────────────────────────────────────────────────────────────

def run_bot():
    import asyncio as _asyncio
    import time as _time
    import random as _r

    if not BOT_TOKEN:
        print("⚠️  DISCORD_BOT_TOKEN chưa set.")
        return
    if not OWNER_ID:
        print("⚠️  OWNER_ID chưa set. Bot dừng để tránh lệnh quản trị không có chủ sở hữu.")
        return

    max_retries = 10
    base_delay = 5

    for attempt in range(1, max_retries + 1):
        try:
            print(f"🔌 Đang kết nối Discord... (lần {attempt}/{max_retries})", flush=True)
            _asyncio.run(bot.start(BOT_TOKEN, reconnect=True))
            break
        except discord.errors.HTTPException as e:
            if e.status == 429 or getattr(e, "code", 0) == 0:
                wait = min(base_delay * (2 ** (attempt - 1)), 300) + _r.uniform(0, 3)
                print(f"⚠️  Rate limit (lần {attempt}). Chờ {wait:.0f}s...", flush=True)
                if attempt < max_retries:
                    _time.sleep(wait)
                    continue
                raise
            raise
        except RuntimeError as e:
            if "already running" in str(e).lower():
                try:
                    bot.run(BOT_TOKEN, log_handler=None)
                    break
                except Exception:
                    pass
            wait = min(base_delay * (2 ** (attempt - 1)), 120) + _r.uniform(0, 2)
            print(f"⚠️  Lỗi (lần {attempt}): {e}. Chờ {wait:.0f}s...", flush=True)
            if attempt < max_retries:
                _time.sleep(wait)
            else:
                raise
        except Exception as e:
            wait = min(base_delay * (2 ** (attempt - 1)), 120) + _r.uniform(0, 2)
            print(f"⚠️  Lỗi (lần {attempt}): {e}. Chờ {wait:.0f}s...", flush=True)
            if attempt < max_retries:
                _time.sleep(wait)
            else:
                raise
