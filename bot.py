import asyncio
import math
import os
import random
import re
import sqlite3
import time
import traceback
from typing import Union

import discord
from discord.ext import commands, tasks

# ---------- config (env vars) ----------
TOKEN = os.environ["DISCORD_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "economy.db")
PREFIX = "?"

MSG_REWARD = int(os.getenv("MSG_REWARD", 5))
MSG_COOLDOWN = int(os.getenv("MSG_COOLDOWN", 60))
DAILY_REWARD = int(os.getenv("DAILY_REWARD", 200))
DM_DELAY = float(os.getenv("DM_DELAY", 3))

VERIFY_CHANNEL_ID = int(os.getenv("VERIFY_CHANNEL_ID", "0"))
WELCOME_CHANNEL_ID = int(os.getenv("WELCOME_CHANNEL_ID", "0"))
VERIFY_CHANNEL_NAME = os.getenv("VERIFY_CHANNEL_NAME", "✅・verify")
RECRUITER_ROLE_NAME = os.getenv("RECRUITER_ROLE_NAME", "[✦︎] Recruiter")
ROOKIE_ROLE_NAME = os.getenv("ROOKIE_ROLE_NAME", "[⟡] Tempest")
WELCOME_INVITE_URL = os.getenv("WELCOME_INVITE_URL", "https://discord.gg/xhBrAxS9f")

INFO_CHANNELS = ["🕊️・clan-relations", "🏛️・clan-history", "🏆・ranks-info"]
REQUEST_COOLDOWN = 600  # seconds before someone can send another request

STAFF_APPS_CHANNEL_ID = int(os.getenv("STAFF_APPS_CHANNEL_ID", "0"))
STAFF_APPS_CHANNEL_NAME = os.getenv("STAFF_APPS_CHANNEL_NAME", "🐝・staff-apps")
TICKET_ROLE_NAME = os.getenv("TICKET_ROLE_NAME", "[+] Tickets")
UNVERIFIED_ROLE_NAME = os.getenv("UNVERIFIED_ROLE_NAME", "Unverified")
REGIME_DAYS = int(os.getenv("REGIME_DAYS", 7))              # length of one quota cycle
REGIME_QUOTA = int(os.getenv("REGIME_QUOTA", 8))            # recruits needed per cycle to survive
REGIME_REMIND_DAYS = int(os.getenv("REGIME_REMIND_DAYS", 3))  # DM this many days before the cycle ends

BLUE = discord.Color(0x4F7CC4)
GREEN = discord.Color(0x4E9F6D)
GREY = discord.Color(0x4E5058)
DARK = discord.Color(0x2B2D31)

# ---------- bot setup ----------
intents = discord.Intents.default()
intents.members = True
intents.message_content = True


class ClanBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=PREFIX,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )

    async def setup_hook(self):
        # keeps buttons working after restarts
        self.add_view(EntryPanelView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        self.add_dynamic_items(ReviewButton)
        regime_check.start()


bot = ClanBot()

# ---------- database ----------
db = sqlite3.connect(DB_PATH)
db.execute(
    """CREATE TABLE IF NOT EXISTS users (
        guild_id   INTEGER,
        user_id    INTEGER,
        balance    INTEGER DEFAULT 0,
        last_earn  REAL    DEFAULT 0,
        last_daily REAL    DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS verifications (
        guild_id     INTEGER,
        user_id      INTEGER,
        recruiter_id INTEGER,
        verified_at  REAL,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
existing_cols = {row[1] for row in db.execute("PRAGMA table_info(verifications)")}
for col, col_type in [
    ("ign", "TEXT"),
    ("region", "TEXT"),
    ("tier_est", "TEXT"),
    ("status", "TEXT"),
    ("requested_at", "REAL"),
]:
    if col not in existing_cols:
        db.execute(f"ALTER TABLE verifications ADD COLUMN {col} {col_type}")
db.execute(
    """CREATE TABLE IF NOT EXISTS join_panels (
        guild_id   INTEGER,
        user_id    INTEGER,
        channel_id INTEGER,
        message_id INTEGER,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS tickets (
        guild_id   INTEGER,
        channel_id INTEGER PRIMARY KEY,
        user_id    INTEGER,
        opened_at  REAL,
        status     TEXT
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS regime (
        guild_id     INTEGER,
        user_id      INTEGER,
        points       INTEGER DEFAULT 0,
        last_recruit REAL,
        base_nick    TEXT,
        period_start REAL,
        period_count INTEGER DEFAULT 0,
        reminded     INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
regime_cols = {row[1] for row in db.execute("PRAGMA table_info(regime)")}
for col, col_type in [("period_start", "REAL"), ("period_count", "INTEGER DEFAULT 0"), ("reminded", "INTEGER DEFAULT 0")]:
    if col not in regime_cols:
        db.execute(f"ALTER TABLE regime ADD COLUMN {col} {col_type}")
db.execute("UPDATE regime SET period_start = ? WHERE period_start IS NULL", (time.time(),))
db.execute("UPDATE regime SET period_count = 0 WHERE period_count IS NULL")
db.execute("UPDATE regime SET reminded = 0 WHERE reminded IS NULL")
db.execute(
    """CREATE TABLE IF NOT EXISTS regime_credits (
        guild_id     INTEGER,
        recruit_id   INTEGER,
        recruiter_id INTEGER,
        at           REAL,
        PRIMARY KEY (guild_id, recruit_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS regime_exempt (
        guild_id INTEGER,
        user_id  INTEGER,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS ping_seen (
        guild_id INTEGER,
        user_id  INTEGER,
        PRIMARY KEY (guild_id, user_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER,
        key      TEXT,
        value    TEXT,
        PRIMARY KEY (guild_id, key)
    )"""
)
db.commit()


def get_user(guild_id, user_id):
    db.execute("INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id))
    row = db.execute(
        "SELECT balance, last_earn, last_daily FROM users WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    ).fetchone()
    return {"balance": row[0], "last_earn": row[1], "last_daily": row[2]}


def add_balance(guild_id, user_id, amount):
    get_user(guild_id, user_id)
    db.execute(
        "UPDATE users SET balance = balance + ? WHERE guild_id = ? AND user_id = ?",
        (amount, guild_id, user_id),
    )
    db.commit()


def save_request(guild_id, user_id, recruiter_id, intake):
    db.execute(
        """INSERT INTO verifications
             (guild_id, user_id, recruiter_id, ign, region, tier_est, status, requested_at)
           VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
           ON CONFLICT(guild_id, user_id) DO UPDATE SET
             recruiter_id = excluded.recruiter_id,
             ign = excluded.ign,
             region = excluded.region,
             tier_est = excluded.tier_est,
             status = 'pending',
             requested_at = excluded.requested_at,
             verified_at = NULL""",
        (guild_id, user_id, recruiter_id, intake["ign"], intake["region"], intake["tier"], time.time()),
    )
    db.commit()


def set_status(guild_id, user_id, recruiter_id, old, new) -> bool:
    """Change status only if it's still what we expect. Stops double clicks and stale buttons."""
    cur = db.execute(
        """UPDATE verifications SET status = ?, verified_at = ?
           WHERE guild_id = ? AND user_id = ? AND recruiter_id = ? AND status = ?""",
        (new, time.time() if new == "verified" else None, guild_id, user_id, recruiter_id, old),
    )
    db.commit()
    return cur.rowcount == 1


# ---------- helpers ----------
def clean_name(name: str) -> str:
    # ignore invisible emoji variation selectors when matching names
    return name.replace("\ufe0f", "").replace("\ufe0e", "").lower()


def find_channel(guild: discord.Guild, name: str):
    wanted = clean_name(name)
    return discord.utils.find(lambda c: clean_name(c.name) == wanted, guild.channels)


def find_role(guild: discord.Guild, name: str):
    wanted = clean_name(name)
    return discord.utils.find(lambda r: clean_name(r.name) == wanted, guild.roles)


def get_recruiters_all(guild: discord.Guild) -> list[discord.Member]:
    wanted = clean_name(RECRUITER_ROLE_NAME)
    seen, out = set(), []
    for role in guild.roles:
        if clean_name(role.name) != wanted:
            continue
        for member in role.members:
            if member.bot or member.id in seen:
                continue
            seen.add(member.id)
            out.append(member)
    return out


def get_recruiters(guild: discord.Guild) -> list[discord.Member]:
    return sorted(get_recruiters_all(guild), key=lambda m: m.display_name.lower())


def make_nick(ign: str, region: str) -> str:
    """'IGN | REGION', trimmed to discord's 32 char nickname limit."""
    suffix = f" | {region.strip().upper()}"
    ign = " ".join(ign.split())
    return (ign[: max(1, 32 - len(suffix))] + suffix)[:32]


def note_embed(text: str, title: str | None = None, color: discord.Color = BLUE) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=color)


def get_verify_channel(guild: discord.Guild):
    channel = guild.get_channel(VERIFY_CHANNEL_ID) or find_channel(guild, VERIFY_CHANNEL_NAME)
    return channel if isinstance(channel, discord.TextChannel) else None


async def get_welcome_channel(guild: discord.Guild):
    if WELCOME_CHANNEL_ID:
        channel = guild.get_channel(WELCOME_CHANNEL_ID)
        if channel:
            return channel
    match = re.search(r"discord(?:\.gg|(?:app)?\.com/invite)/([A-Za-z0-9-]+)", WELCOME_INVITE_URL)
    if match:
        try:
            for invite in await guild.invites():
                if invite.code == match.group(1) and invite.channel:
                    channel = guild.get_channel(invite.channel.id)
                    if isinstance(channel, discord.TextChannel):
                        return channel
        except discord.HTTPException:
            pass
    return guild.system_channel


def panel_embed(guild: discord.Guild, member: discord.Member | None = None) -> discord.Embed:
    who = f"{member.mention}, to" if member else "To"
    embed = discord.Embed(
        description=(
            f"**Welcome to {guild.name}!**\n\n"
            f"{who} get verified click **Start Verification** below.\n\n"
            "You'll fill in your Minecraft IGN, region and tier, "
            "then pick the member who recruited you."
        ),
        color=BLUE,
        timestamp=discord.utils.utcnow(),
    )
    if member:
        embed.set_thumbnail(url=member.display_avatar.url)
    elif guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)
    return embed


async def post_welcome(member: discord.Member, recruiter: discord.Member) -> bool:
    guild = member.guild
    channel = await get_welcome_channel(guild)
    if not channel:
        return False

    links = []
    for name in INFO_CHANNELS:
        found = find_channel(guild, name)
        links.append(found.mention if found else f"#{name}")

    embed = discord.Embed(
        description=f"**Welcome to {guild.name}, {member.display_name}!**\nYou're now **{ROOKIE_ROLE_NAME}**.",
        color=BLUE,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Start here", value="\n".join(links), inline=False)
    embed.add_field(name="Recruited by", value=recruiter.mention, inline=False)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)
    try:
        await channel.send(member.mention, embed=embed)
    except discord.HTTPException:
        return False
    return True


async def delete_join_panel(guild: discord.Guild, user_id: int):
    """Remove someone's join ping so the verify channel doesn't pile up."""
    row = db.execute(
        "SELECT channel_id, message_id FROM join_panels WHERE guild_id = ? AND user_id = ?",
        (guild.id, user_id),
    ).fetchone()
    if not row:
        return
    db.execute("DELETE FROM join_panels WHERE guild_id = ? AND user_id = ?", (guild.id, user_id))
    db.commit()
    channel = guild.get_channel(row[0])
    if channel:
        try:
            await channel.get_partial_message(row[1]).delete()
        except discord.HTTPException:
            pass


def find_unverified_role(guild: discord.Guild):
    role = find_role(guild, UNVERIFIED_ROLE_NAME)
    if role:
        return role
    # fall back to any role with "unverified" in its name
    return discord.utils.find(lambda r: "unverified" in clean_name(r.name), guild.roles)


async def finish_join_panel(guild: discord.Guild, member: discord.Member):
    """After verifying, keep the join message but turn it into a 'verified' note."""
    row = db.execute(
        "SELECT channel_id, message_id FROM join_panels WHERE guild_id = ? AND user_id = ?",
        (guild.id, member.id),
    ).fetchone()
    if not row:
        return
    db.execute("DELETE FROM join_panels WHERE guild_id = ? AND user_id = ?", (guild.id, member.id))
    db.commit()
    channel = guild.get_channel(row[0])
    if not channel:
        return
    try:
        await channel.get_partial_message(row[1]).edit(
            embed=discord.Embed(description=f"{member.mention} is verified.", color=GREEN),
            view=None,
        )
    except discord.HTTPException:
        pass


async def grant_verification(guild, member, recruiter, ign, region):
    """Give the role and set the nickname. Returns (ok, notes). notes say exactly what went wrong."""
    me = guild.me
    role = find_role(guild, ROOKIE_ROLE_NAME)
    if not role:
        return False, [f"role '{ROOKIE_ROLE_NAME}' doesn't exist (check the name / ROOKIE_ROLE_NAME env var)"]
    if not me.guild_permissions.manage_roles:
        return False, ["the bot is missing the Manage Roles permission"]
    if role >= me.top_role:
        return False, [f"the bot's highest role must be above '{role.name}' (drag the bot's role up in server settings)"]

    try:
        await member.add_roles(role, reason=f"verified by {recruiter}")
    except discord.HTTPException as e:
        return False, [f"discord refused the role: {e.text}"]

    notes = []
    unverified = find_unverified_role(guild)
    if unverified and unverified in member.roles:
        if unverified.managed or unverified >= me.top_role:
            notes.append(f"couldn't remove '{unverified.name}' (bot's role must be above it)")
        else:
            try:
                await member.remove_roles(unverified, reason=f"verified by {recruiter}")
            except discord.HTTPException as e:
                notes.append(f"couldn't remove '{unverified.name}' ({e.text})")

    if guild.owner_id == member.id:
        notes.append("couldn't set nickname (server owners can't be renamed by bots)")
    elif not me.guild_permissions.manage_nicknames:
        notes.append("couldn't set nickname (bot is missing Manage Nicknames)")
    elif member.top_role >= me.top_role:
        notes.append("couldn't set nickname (their top role is above the bot's)")
    else:
        try:
            await member.edit(nick=make_nick(ign, region), reason=f"verified by {recruiter}")
        except discord.HTTPException as e:
            notes.append(f"couldn't set nickname ({e.text})")
    return True, notes


# ---------- recruiter review (buttons in DM) ----------
class ReviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"review:(?P<action>verify|ignore):(?P<guild>\d+):(?P<user>\d+)",
):
    def __init__(self, action: str, guild_id: int, user_id: int):
        super().__init__(
            discord.ui.Button(
                label=action.title(),
                style=discord.ButtonStyle.success if action == "verify" else discord.ButtonStyle.secondary,
                custom_id=f"review:{action}:{guild_id}:{user_id}",
            )
        )
        self.action = action
        self.guild_id = guild_id
        self.user_id = user_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["guild"]), int(match["user"]))

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        key = (self.guild_id, self.user_id, interaction.user.id)

        async def close(note: str, color: discord.Color = GREY):
            old = interaction.message.embeds[0] if interaction.message.embeds else None
            embed = old.copy() if old else discord.Embed()
            embed.color = color
            embed.set_footer(text=note)
            await interaction.edit_original_response(embed=embed, view=None)

        if self.action == "ignore":
            done = set_status(*key, "pending", "ignored")
            return await close("ignored" if done else "this request is no longer active")

        guild = bot.get_guild(self.guild_id)
        if not guild:
            return await close("i'm not in that server anymore")

        recruiter = guild.get_member(interaction.user.id)
        if not recruiter or recruiter not in get_recruiters_all(guild):
            return await close("you no longer have the recruiter role")

        member = guild.get_member(self.user_id)
        if not member:
            return await close("they left the server")

        row = db.execute(
            "SELECT ign, region FROM verifications WHERE guild_id = ? AND user_id = ?",
            (self.guild_id, self.user_id),
        ).fetchone()
        if not row:
            return await close("this request is no longer active")
        ign, region = row

        if not set_status(*key, "pending", "verified"):
            return await close("this request is no longer active")

        try:
            ok, problems = await grant_verification(guild, member, recruiter, ign, region)
        except Exception as e:
            traceback.print_exc()
            ok, problems = False, [f"unexpected error: {e!r}"]

        if not ok:
            set_status(*key, "verified", "pending")  # keep the buttons usable
            return await interaction.followup.send(
                "couldn't verify: " + "; ".join(problems) + "\nfix that, then press Verify again."
            )

        try:
            await finish_join_panel(guild, member)
            posted = await post_welcome(member, recruiter)
        except Exception:
            traceback.print_exc()
            posted = False

        try:
            regime_notes = await award_point(guild, recruiter, member)
        except Exception:
            traceback.print_exc()
            regime_notes = []

        notes = ["verified"] + problems + regime_notes
        if not posted:
            notes.append("couldn't post welcome message")
        await close(" · ".join(notes), GREEN)

        try:
            await member.send(
                embed=note_embed(f"You've been verified in **{guild.name}**. Welcome!", color=GREEN)
            )
        except discord.HTTPException:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        traceback.print_exception(type(error), error, error.__traceback__)
        try:
            await interaction.followup.send(f"something broke: {error!r}")
        except discord.HTTPException:
            pass


# ---------- intake ----------
PICKER_PAGE_SIZE = 10  # discord allows 10 embeds per message


class RecruiterSelect(discord.ui.Select):
    def __init__(self, recruiters, intake):
        super().__init__(
            placeholder="select your recruiter",
            options=[
                discord.SelectOption(label=m.display_name[:100], value=str(m.id), description=f"@{m.name}"[:100])
                for m in recruiters
            ],
        )
        self.intake = intake

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild, user = interaction.guild, interaction.user
        picker = self.view

        async def reply(text: str, color: discord.Color = BLUE):
            await interaction.edit_original_response(
                content=None, embeds=[note_embed(text, color=color)], view=None
            )

        async def retry(text: str):
            content, embeds = picker.render(error=text)
            await interaction.edit_original_response(content=content, embeds=embeds, view=picker)

        row = db.execute(
            "SELECT status, requested_at FROM verifications WHERE guild_id = ? AND user_id = ?",
            (guild.id, user.id),
        ).fetchone()
        if row and row[0] in ("pending", "ignored") and time.time() - (row[1] or 0) < REQUEST_COOLDOWN:
            return await reply("You already sent a request. Wait a few minutes before trying again.", GREY)

        recruiter = guild.get_member(int(self.values[0]))
        if not recruiter or recruiter not in get_recruiters_all(guild):
            return await retry("They're not a recruiter anymore. Pick someone else.")

        # save before sending so the buttons work the moment the DM lands
        save_request(guild.id, user.id, recruiter.id, self.intake)

        embed = discord.Embed(title="Verification request", color=BLUE, timestamp=discord.utils.utcnow())
        embed.description = f"{user.mention} says you recruited them."
        embed.add_field(name="IGN", value=discord.utils.escape_markdown(self.intake["ign"]))
        embed.add_field(name="Region", value=discord.utils.escape_markdown(self.intake["region"]))
        embed.add_field(name="Tier", value=discord.utils.escape_markdown(self.intake["tier"]))
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)

        view = discord.ui.View(timeout=None)
        view.add_item(ReviewButton("verify", guild.id, user.id))
        view.add_item(ReviewButton("ignore", guild.id, user.id))

        try:
            await recruiter.send(embed=embed, view=view)
        except discord.HTTPException:
            set_status(guild.id, user.id, recruiter.id, "pending", "failed")
            return await retry("Couldn't DM them. Ask them to open their DMs, or pick someone else.")

        await reply(
            f"Request sent to **{recruiter.display_name}**.\nYou'll get the role once they verify you.",
            GREEN,
        )


class PageButton(discord.ui.Button):
    def __init__(self, label: str, step: int, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.step = step

    async def callback(self, interaction: discord.Interaction):
        picker = self.view
        picker.page = max(0, min(picker.pages - 1, picker.page + self.step))
        picker.rebuild()
        content, embeds = picker.render()
        await interaction.response.edit_message(content=content, embeds=embeds, view=picker)


class RecruiterPicker(discord.ui.View):
    """Every recruiter, 10 per page, each shown with their name and server avatar."""

    def __init__(self, recruiters, intake):
        super().__init__(timeout=300)
        self.recruiters = recruiters
        self.intake = intake
        self.page = 0
        self.pages = max(1, math.ceil(len(recruiters) / PICKER_PAGE_SIZE))
        self.rebuild()

    def current(self):
        start = self.page * PICKER_PAGE_SIZE
        return self.recruiters[start : start + PICKER_PAGE_SIZE]

    def rebuild(self):
        self.clear_items()
        self.add_item(RecruiterSelect(self.current(), self.intake))
        if self.pages > 1:
            self.add_item(PageButton("Prev", -1, self.page == 0))
            counter = discord.ui.Button(label=f"{self.page + 1}/{self.pages}", disabled=True)
            self.add_item(counter)
            self.add_item(PageButton("Next", 1, self.page >= self.pages - 1))

    def render(self, error: str | None = None):
        head = "**Who recruited you?**"
        if self.pages > 1:
            head += f" · page {self.page + 1}/{self.pages}"
        head += "\nPick the member who recruited you. They'll get a request to verify you."
        if error:
            head = f"{error}\n\n{head}"
        embeds = []
        for member in self.current():
            embed = discord.Embed(color=DARK)
            embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
            embeds.append(embed)
        return head, embeds


class IntakeModal(discord.ui.Modal, title="Verification"):
    ign = discord.ui.TextInput(label="Minecraft IGN", max_length=32)
    region = discord.ui.TextInput(label="Region", placeholder="NA / EU / AS / SA / AU / AF", max_length=24)
    tier = discord.ui.TextInput(label="Tier", placeholder="e.g. HT4, or none", max_length=32)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if not guild.chunked:
            try:
                await guild.chunk()
            except Exception:
                pass
        recruiters = [m for m in get_recruiters(guild) if m != interaction.user]
        if not recruiters:
            return await interaction.followup.send(
                embed=note_embed("No recruiters available. Message an admin.", color=GREY), ephemeral=True
            )
        intake = {
            "ign": self.ign.value.strip(),
            "region": self.region.value.strip(),
            "tier": self.tier.value.strip(),
        }
        picker = RecruiterPicker(recruiters, intake)
        content, embeds = picker.render()
        await interaction.followup.send(content=content, embeds=embeds, view=picker, ephemeral=True)


class EntryPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Start Verification",
        style=discord.ButtonStyle.primary,
        custom_id="clan_entry_panel_btn",
    )
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("server only.", ephemeral=True)
        role = find_role(interaction.guild, ROOKIE_ROLE_NAME)
        if role and role in interaction.user.roles:
            return await interaction.response.send_message(
                embed=note_embed("You're already verified.", color=GREY), ephemeral=True
            )
        await interaction.response.send_modal(IntakeModal())


# ---------- staff application tickets ----------
opening_ticket: set[int] = set()


def get_staff_apps_channel(guild: discord.Guild):
    channel = guild.get_channel(STAFF_APPS_CHANNEL_ID) or find_channel(guild, STAFF_APPS_CHANNEL_NAME)
    return channel if isinstance(channel, discord.TextChannel) else None


def existing_ticket(guild: discord.Guild, user_id: int):
    row = db.execute(
        "SELECT channel_id FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open'",
        (guild.id, user_id),
    ).fetchone()
    if not row:
        return None
    channel = guild.get_channel(row[0])
    if channel:
        return channel
    # channel was deleted by hand
    db.execute("UPDATE tickets SET status = 'closed' WHERE channel_id = ?", (row[0],))
    db.commit()
    return None


def ticket_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "user"


def ticket_panel_embed(guild: discord.Guild) -> discord.Embed:
    embed = discord.Embed(
        description=(
            "**Staff applications**\n"
            "Press the button below to open a ticket. "
            "Only you and staff can see it."
        ),
        color=DARK,
    )
    embed.set_footer(text=guild.name)
    return embed


class ApplyModal(discord.ui.Modal, title="Staff application"):
    reason = discord.ui.TextInput(
        label="Why do you want to be staff?",
        style=discord.TextStyle.paragraph,
        max_length=600,
    )
    experience = discord.ui.TextInput(
        label="Previous experience",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=600,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild, user = interaction.guild, interaction.user

        async def reply(text: str, color: discord.Color = DARK):
            await interaction.followup.send(embed=note_embed(text, color=color), ephemeral=True)

        if user.id in opening_ticket:
            return await reply("Hold on, your ticket is being created.")
        opening_ticket.add(user.id)
        try:
            found = existing_ticket(guild, user.id)
            if found:
                return await reply(f"You already have a ticket open: {found.mention}")

            role = find_role(guild, TICKET_ROLE_NAME)
            if not role:
                return await reply("The ticket staff role doesn't exist. Tell an admin.")

            panel_channel = get_staff_apps_channel(guild)
            allowed = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True, attach_files=True
            )
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True,
                    embed_links=True, manage_channels=True,
                ),
                user: allowed,
                role: allowed,
            }
            try:
                channel = await guild.create_text_channel(
                    f"app-{ticket_slug(user.name)}",
                    category=panel_channel.category if panel_channel else None,
                    overwrites=overwrites,
                    topic=f"staff application · {user.id}",
                    reason=f"staff application from {user}",
                )
            except discord.HTTPException as e:
                print(f"ticket create failed: {e!r}")
                return await reply("Couldn't create the ticket. The bot needs Manage Channels. Tell an admin.")

            db.execute(
                "INSERT OR REPLACE INTO tickets (guild_id, channel_id, user_id, opened_at, status) "
                "VALUES (?, ?, ?, ?, 'open')",
                (guild.id, channel.id, user.id, time.time()),
            )
            db.commit()

            embed = discord.Embed(
                description=f"**Staff application**\n{user.mention}",
                color=DARK,
                timestamp=discord.utils.utcnow(),
            )
            embed.add_field(name="Why staff?", value=self.reason.value.strip() or "-", inline=False)
            embed.add_field(name="Experience", value=self.experience.value.strip() or "-", inline=False)
            embed.set_thumbnail(url=user.display_avatar.url)
            await channel.send(
                f"{role.mention} {user.mention}",
                embed=embed,
                view=TicketControlView(),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
            )
            await reply(f"Ticket opened: {channel.mention}", GREEN)
        finally:
            opening_ticket.discard(user.id)


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Apply", style=discord.ButtonStyle.secondary, custom_id="staff_apps_open")
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            return await interaction.response.send_message("server only.", ephemeral=True)
        found = existing_ticket(interaction.guild, interaction.user.id)
        if found:
            return await interaction.response.send_message(
                embed=note_embed(f"You already have a ticket open: {found.mention}"), ephemeral=True
            )
        await interaction.response.send_modal(ApplyModal())


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, custom_id="staff_ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, channel, user = interaction.guild, interaction.channel, interaction.user
        if not guild or not isinstance(user, discord.Member):
            return await interaction.response.send_message("server only.", ephemeral=True)

        row = db.execute(
            "SELECT user_id FROM tickets WHERE channel_id = ? AND status = 'open'", (channel.id,)
        ).fetchone()
        role = find_role(guild, TICKET_ROLE_NAME)
        is_staff = user.guild_permissions.administrator or (role is not None and role in user.roles)
        is_owner = row is not None and row[0] == user.id
        if not (is_staff or is_owner):
            return await interaction.response.send_message(
                embed=note_embed("Only staff or the applicant can close this.", color=GREY), ephemeral=True
            )

        db.execute("UPDATE tickets SET status = 'closed' WHERE channel_id = ?", (channel.id,))
        db.commit()
        await interaction.response.send_message(embed=note_embed("Closing in 5 seconds.", color=GREY))
        await asyncio.sleep(5)
        try:
            await channel.delete(reason=f"ticket closed by {user}")
        except discord.HTTPException:
            pass


# ---------- recruiter regime ----------
def strip_points(nick: str) -> str:
    return re.sub(r"\s*\+\d+$", "", nick).strip()


def make_regime_nick(base: str, points: int) -> str:
    suffix = f" +{points}"
    return (base[: max(1, 32 - len(suffix))] + suffix)[:32]


async def set_nick_safe(guild: discord.Guild, member: discord.Member, nick: str, reason: str):
    """Returns None on success, or a short note saying why it failed."""
    me = guild.me
    if member.nick == nick:
        return None
    if guild.owner_id == member.id:
        return "couldn't update nickname (server owners can't be renamed by bots)"
    if not me.guild_permissions.manage_nicknames:
        return "couldn't update nickname (bot is missing Manage Nicknames)"
    if member.top_role >= me.top_role:
        return "couldn't update nickname (their top role is above the bot's)"
    try:
        await member.edit(nick=nick, reason=reason)
    except discord.HTTPException as e:
        return f"couldn't update nickname ({e.text})"
    return None


async def award_point(guild: discord.Guild, recruiter: discord.Member, recruit: discord.Member) -> list[str]:
    """+1 point for a recruiter when someone they recruited gets verified."""
    notes = []
    query = "SELECT points, base_nick, period_count FROM regime WHERE guild_id = ? AND user_id = ?"
    row = db.execute(query, (guild.id, recruiter.id)).fetchone()
    if not row:
        # holding the recruiter role means you're in the regime
        added, _ = await enroll_member(guild, recruiter, nick_points(recruiter) or 0, bot.user)
        row = db.execute(query, (guild.id, recruiter.id)).fetchone()
        if not row:
            return []
        if added:
            notes.append("joined the regime")

    # one credit per recruit, so rejoining/re-verifying can't farm points
    cur = db.execute(
        "INSERT OR IGNORE INTO regime_credits (guild_id, recruit_id, recruiter_id, at) VALUES (?, ?, ?, ?)",
        (guild.id, recruit.id, recruiter.id, time.time()),
    )
    if cur.rowcount == 0:
        db.commit()
        return notes + ["no point (they were already counted)"]

    points = row[0] + 1
    count = row[2] + 1
    db.execute(
        "UPDATE regime SET points = ?, last_recruit = ?, period_count = ? WHERE guild_id = ? AND user_id = ?",
        (points, time.time(), count, guild.id, recruiter.id),
    )
    db.commit()

    notes.append(f"+1 point ({points}) · quota {min(count, REGIME_QUOTA)}/{REGIME_QUOTA}")
    problem = await set_nick_safe(guild, recruiter, make_regime_nick(row[1], points), "regime point")
    if problem:
        notes.append(problem)
    return notes


async def demote_recruiter(guild: discord.Guild, member: discord.Member, base: str, dm: bool = True) -> list[str]:
    """Remove the recruiter role and put their nickname back."""
    me = guild.me
    notes = []
    role = find_role(guild, RECRUITER_ROLE_NAME)
    if role and role in member.roles:
        if role.managed or role >= me.top_role or not me.guild_permissions.manage_roles:
            notes.append("couldn't remove the recruiter role (check the bot's role position)")
        else:
            try:
                await member.remove_roles(role, reason="regime: removed")
            except discord.HTTPException as e:
                notes.append(f"couldn't remove the recruiter role ({e.text})")

    problem = await set_nick_safe(guild, member, base, "regime: removed")
    if problem:
        notes.append(problem)

    if dm:
        try:
            await member.send(
                embed=note_embed(
                    f"You were removed as a recruiter in **{guild.name}**. "
                    f"You didn't recruit {REGIME_QUOTA} players within {REGIME_DAYS} days.",
                    color=GREY,
                )
            )
        except discord.HTTPException:
            pass
    return notes


def expand_targets(targets) -> list[discord.Member]:
    """Members and roles -> a flat list of unique, non-bot members."""
    seen, out = set(), []
    for target in targets:
        members = target.members if isinstance(target, discord.Role) else [target]
        for member in members:
            if member.bot or member.id in seen:
                continue
            seen.add(member.id)
            out.append(member)
    return out


def targets_include_everyone(targets) -> bool:
    return any(isinstance(t, discord.Role) and t.is_default() for t in targets)


def is_exempt(guild_id: int, user_id: int) -> bool:
    return db.execute(
        "SELECT 1 FROM regime_exempt WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
    ).fetchone() is not None


async def enroll_member(guild: discord.Guild, member: discord.Member, points: int, actor):
    """Put someone in the regime and make sure they have the recruiter role. Returns (added, notes)."""
    if db.execute(
        "SELECT 1 FROM regime WHERE guild_id = ? AND user_id = ?", (guild.id, member.id)
    ).fetchone():
        return False, []

    now = time.time()
    base = strip_points(member.nick or member.display_name)
    db.execute(
        "INSERT INTO regime (guild_id, user_id, points, last_recruit, base_nick, period_start, period_count, reminded) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, 0)",
        (guild.id, member.id, points, now, base, now),
    )
    db.commit()

    notes = []
    role = find_role(guild, RECRUITER_ROLE_NAME)
    me = guild.me
    if not role:
        notes.append("recruiter role not found")
    elif role not in member.roles:
        if role.managed or role >= me.top_role or not me.guild_permissions.manage_roles:
            notes.append("couldn't give the recruiter role (check the bot's role position)")
        else:
            try:
                await member.add_roles(role, reason=f"regime: added by {actor}")
            except discord.HTTPException:
                notes.append("couldn't give the recruiter role to everyone")
    return True, notes


def nick_points(member: discord.Member):
    """Reads the points out of a nickname like 'TwilightSabby | EU +30'."""
    m = re.search(r"\+(\d+)\s*$", member.display_name)
    return int(m.group(1)) if m else None


async def sync_regime(guild: discord.Guild):
    """Import recruiters who already have a '+N' nickname. Returns (imported, skipped)."""
    role = find_role(guild, RECRUITER_ROLE_NAME)
    imported, skipped = [], []
    if not role:
        return imported, skipped
    now = time.time()
    for member in role.members:
        if member.bot:
            continue
        if db.execute(
            "SELECT 1 FROM regime WHERE guild_id = ? AND user_id = ?", (guild.id, member.id)
        ).fetchone():
            continue
        points = nick_points(member)
        if points is None:
            skipped.append(member)
            continue
        db.execute(
            "INSERT INTO regime (guild_id, user_id, points, last_recruit, base_nick, period_start, period_count, reminded) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, 0)",
            (guild.id, member.id, points, now, strip_points(member.display_name), now),
        )
        imported.append((member, points))
    db.commit()
    return imported, skipped


@tasks.loop(minutes=10)
async def regime_check():
    now = time.time()
    period = REGIME_DAYS * 86400
    rows = db.execute(
        "SELECT guild_id, user_id, base_nick, period_start, period_count, reminded FROM regime"
    ).fetchall()
    exempt = set(db.execute("SELECT guild_id, user_id FROM regime_exempt").fetchall())
    for guild_id, user_id, base, start, count, reminded in rows:
        try:
            guild = bot.get_guild(guild_id)
            if not guild:
                continue
            end = start + period

            # cycle is over
            if now >= end:
                if count >= REGIME_QUOTA or (guild_id, user_id) in exempt:
                    # quota met (or exempt): survive, start a fresh cycle
                    new_start = start + period
                    if new_start + period <= now:  # bot was offline a long time
                        new_start = now
                    db.execute(
                        "UPDATE regime SET period_start = ?, period_count = 0, reminded = 0 "
                        "WHERE guild_id = ? AND user_id = ?",
                        (new_start, guild_id, user_id),
                    )
                    db.commit()
                else:
                    db.execute("DELETE FROM regime WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
                    db.commit()
                    member = guild.get_member(user_id)
                    if member:
                        notes = await demote_recruiter(guild, member, base)
                        print(f"regime: demoted {member} in {guild.name}" + (f" ({'; '.join(notes)})" if notes else ""))
                continue

            # reminder a few days before the cycle ends
            if (
                not reminded
                and count < REGIME_QUOTA
                and (guild_id, user_id) not in exempt
                and now >= end - REGIME_REMIND_DAYS * 86400
            ):
                db.execute(
                    "UPDATE regime SET reminded = 1 WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
                )
                db.commit()
                member = guild.get_member(user_id)
                if member:
                    need = REGIME_QUOTA - count
                    embed = discord.Embed(
                        title="Recruiter quota",
                        description=(
                            f"Your quota ends <t:{int(end)}:R>.\n"
                            f"You've recruited **{count}/{REGIME_QUOTA}** this cycle. "
                            f"Recruit **{need}** more player{'s' if need != 1 else ''} or you'll be demoted."
                        ),
                        color=DARK,
                    )
                    embed.set_footer(text=guild.name)
                    try:
                        await member.send(embed=embed)
                    except discord.HTTPException:
                        pass
        except Exception:
            traceback.print_exc()


@regime_check.before_loop
async def _before_regime_check():
    await bot.wait_until_ready()


REGIME_PAGE_SIZE = 8


def quota_bar(count: int) -> str:
    width = 8
    filled = width if count >= REGIME_QUOTA else round(count / REGIME_QUOTA * width)
    return "▰" * filled + "▱" * (width - filled)


class RegimeView(discord.ui.View):
    def __init__(self, guild: discord.Guild, rows, exempt: set, author_id: int):
        super().__init__(timeout=120)
        self.guild = guild
        self.rows = rows
        self.exempt = exempt
        self.author_id = author_id
        self.page = 0
        self.pages = max(1, math.ceil(len(rows) / REGIME_PAGE_SIZE))
        self.message = None
        self.sync_buttons()

    def sync_buttons(self):
        self.prev_button.disabled = self.page == 0
        self.next_button.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        total = sum(r[1] for r in self.rows)
        met = sum(1 for r in self.rows if r[3] >= REGIME_QUOTA)
        head = f"**{len(self.rows)}** members · **{total}** points · **{met}** on quota\n\n"

        start = self.page * REGIME_PAGE_SIZE
        entries = []
        for rank, (uid, pts, period_start, count) in enumerate(self.rows[start : start + REGIME_PAGE_SIZE], start + 1):
            top = f"`{rank}.` <@{uid}> · **+{pts}**"
            if uid in self.exempt:
                bottom = "exempt from quota"
            else:
                bottom = f"{quota_bar(count)} `{min(count, REGIME_QUOTA)}/{REGIME_QUOTA}`"
                bottom += " · done" if count >= REGIME_QUOTA else f" · ends <t:{int(period_start + REGIME_DAYS * 86400)}:R>"
            entries.append(f"{top}\n{bottom}")

        embed = discord.Embed(
            title="Recruiter regime",
            description=head + "\n\n".join(entries),
            color=BLUE,
        )
        if self.guild.icon:
            embed.set_thumbnail(url=self.guild.icon.url)
        footer = f"{REGIME_QUOTA} recruits per {REGIME_DAYS} days or you're demoted"
        if self.pages > 1:
            footer = f"page {self.page + 1}/{self.pages} · " + footer
        embed.set_footer(text=footer)
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("run `?regime` yourself to flip pages.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self.sync_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self.sync_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


@bot.group(invoke_without_command=True)
@commands.guild_only()
async def regime(ctx):
    rows = db.execute(
        "SELECT user_id, points, period_start, period_count FROM regime WHERE guild_id = ? "
        "ORDER BY points DESC, period_count DESC",
        (ctx.guild.id,),
    ).fetchall()
    if not rows:
        return await ctx.send("nobody in the regime yet.")
    exempt = {r[0] for r in db.execute("SELECT user_id FROM regime_exempt WHERE guild_id = ?", (ctx.guild.id,))}
    view = RegimeView(ctx.guild, rows, exempt, ctx.author.id)
    if view.pages == 1:
        await ctx.send(embed=view.embed())
    else:
        view.message = await ctx.send(embed=view.embed(), view=view)


@regime.command(name="add")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_add(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]], points: int = 0):
    """?regime add @user  or  ?regime add @role (adds everyone with that role)."""
    if points < 0 or targets_include_everyone(targets):
        return await ctx.send("no.")
    members = expand_targets(targets)
    if not members:
        return await ctx.send("nobody to add.")

    added, already, notes = [], 0, set()
    async with ctx.typing():
        for member in members:
            ok, member_notes = await enroll_member(ctx.guild, member, points, ctx.author)
            if ok:
                added.append(member)
            else:
                already += 1
            notes.update(member_notes)

    end = int(time.time() + REGIME_DAYS * 86400)
    if not added:
        msg = "everyone is already in the regime."
    elif len(added) == 1 and not already:
        msg = f"{added[0].display_name} is in the regime. Quota: {REGIME_QUOTA} recruits by <t:{end}:R>."
    else:
        msg = f"added {len(added)} to the regime" + (f" ({already} already in)" if already else "")
        msg += f". Quota: {REGIME_QUOTA} recruits by <t:{end}:R>."
    if notes:
        msg += "\n" + "\n".join(sorted(notes))
    await ctx.send(msg)


@regime.command(name="remove")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_remove(ctx, member: discord.Member):
    row = db.execute(
        "SELECT base_nick FROM regime WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id)
    ).fetchone()
    if not row:
        return await ctx.send("not in the regime.")
    db.execute("DELETE FROM regime WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    db.commit()
    notes = await demote_recruiter(ctx.guild, member, row[0], dm=False)
    msg = f"{member.display_name} removed."
    if notes:
        msg += "\n" + "\n".join(notes)
    await ctx.send(msg)


def regime_nick(base: str, points: int) -> str:
    return base if points <= 0 else make_regime_nick(base, points)


async def change_points(ctx, targets, amount: int, sign: int):
    """Add (sign=1) or remove (sign=-1) points for regime members. Targets can be users and roles."""
    if amount <= 0 or targets_include_everyone(targets):
        return await ctx.send("no.")
    members = expand_targets(targets)
    if not members:
        return await ctx.send("nobody to update.")

    changed, skipped, nick_fail = [], 0, 0
    async with ctx.typing():
        for member in members:
            row = db.execute(
                "SELECT points, base_nick FROM regime WHERE guild_id = ? AND user_id = ?",
                (ctx.guild.id, member.id),
            ).fetchone()
            if not row:
                skipped += 1
                continue
            total = max(0, row[0] + sign * amount)
            db.execute(
                "UPDATE regime SET points = ? WHERE guild_id = ? AND user_id = ?",
                (total, ctx.guild.id, member.id),
            )
            db.commit()
            if await set_nick_safe(ctx.guild, member, regime_nick(row[1], total), "regime points changed"):
                nick_fail += 1
            changed.append((member, total))

    if not changed:
        return await ctx.send("none of them are in the regime.")
    verb = "added" if sign > 0 else "removed"
    if len(changed) == 1:
        msg = f"{verb} {amount} for {changed[0][0].display_name}. now +{changed[0][1]}."
    else:
        msg = f"{verb} {amount} point{'s' if amount != 1 else ''} for {len(changed)} members."
    if skipped:
        msg += f"\n{skipped} not in the regime."
    if nick_fail:
        msg += f"\ncouldn't update {nick_fail} nickname{'s' if nick_fail != 1 else ''}."
    await ctx.send(msg)


@regime.group(name="points", invoke_without_command=True)
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_points(ctx):
    await ctx.send("`?regime points add @user/@role n`\n`?regime points remove @user/@role n`\n`?regime points reset [@user/@role]`")


@regime_points.command(name="add")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_points_add(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]], amount: int):
    await change_points(ctx, targets, amount, 1)


@regime_points.command(name="remove")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_points_remove(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]], amount: int):
    await change_points(ctx, targets, amount, -1)


@regime_points.command(name="reset")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_points_reset(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]]):
    """No target = reset points for the whole regime."""
    if targets_include_everyone(targets):
        return await ctx.send("no.")

    if targets:
        ids = [m.id for m in expand_targets(targets)]
    else:
        ids = [r[0] for r in db.execute("SELECT user_id FROM regime WHERE guild_id = ?", (ctx.guild.id,))]
        if not ids:
            return await ctx.send("nobody in the regime.")
        await ctx.send(
            f"reset points for all {len(ids)} regime members and restore their nicknames? "
            "type `confirm`. anything else cancels."
        )

        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel

        try:
            reply = await bot.wait_for("message", check=check, timeout=30)
        except asyncio.TimeoutError:
            return await ctx.send("timed out.")
        if reply.content.strip().lower() != "confirm":
            return await ctx.send("cancelled.")

    done, nick_fail = 0, 0
    async with ctx.typing():
        for uid in ids:
            row = db.execute(
                "SELECT base_nick FROM regime WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, uid)
            ).fetchone()
            if not row:
                continue
            db.execute("UPDATE regime SET points = 0 WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, uid))
            db.commit()
            done += 1
            member = ctx.guild.get_member(uid)
            if member:
                if await set_nick_safe(ctx.guild, member, row[0], "regime points reset"):
                    nick_fail += 1
                await asyncio.sleep(0.3)

    msg = f"reset points for {done} member{'s' if done != 1 else ''}."
    if nick_fail:
        msg += f"\ncouldn't update {nick_fail} nickname{'s' if nick_fail != 1 else ''}."
    await ctx.send(msg)


async def start_new_quota(ctx):
    """New week: quota progress AND points go back to 0 for everyone in the regime."""
    rows = db.execute("SELECT user_id, base_nick FROM regime WHERE guild_id = ?", (ctx.guild.id,)).fetchall()
    if not rows:
        return await ctx.send("nobody in the regime.")

    now = time.time()
    db.execute(
        "UPDATE regime SET period_start = ?, period_count = 0, reminded = 0, points = 0 WHERE guild_id = ?",
        (now, ctx.guild.id),
    )
    db.execute("DELETE FROM regime_credits WHERE guild_id = ?", (ctx.guild.id,))
    db.commit()

    nick_fail = 0
    async with ctx.typing():
        for uid, base in rows:
            member = ctx.guild.get_member(uid)
            # only touch nicknames that actually carry a +N
            if member and member.nick and re.search(r"\+\d+\s*$", member.nick):
                if await set_nick_safe(ctx.guild, member, base, "new quota"):
                    nick_fail += 1
                await asyncio.sleep(0.3)

    end = int(now + REGIME_DAYS * 86400)
    msg = (
        f"new quota started for {len(rows)} member{'s' if len(rows) != 1 else ''}. "
        f"points reset to 0. {REGIME_QUOTA} recruits by <t:{end}:R>."
    )
    if nick_fail:
        msg += f"\ncouldn't update {nick_fail} nickname{'s' if nick_fail != 1 else ''}."
    await ctx.send(msg)


@bot.group(name="new", invoke_without_command=True)
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def new_group(ctx):
    await ctx.send("did you mean `?new quota`?")


@new_group.command(name="quota")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def new_quota(ctx):
    await start_new_quota(ctx)


@bot.command(name="newquota")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def newquota(ctx):
    await start_new_quota(ctx)


@regime.group(name="exempt", invoke_without_command=True)
@commands.guild_only()
async def regime_exempt(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]]):
    """?regime exempt  lists. ?regime exempt @user/@role  exempts them from the quota."""
    if not targets:
        rows = db.execute("SELECT user_id FROM regime_exempt WHERE guild_id = ?", (ctx.guild.id,)).fetchall()
        if not rows:
            return await ctx.send("nobody is exempt.")
        embed = discord.Embed(
            title="Exempt from quota",
            description="\n".join(f"<@{uid}>" for (uid,) in rows[:50]),
            color=DARK,
        )
        return await ctx.send(embed=embed)

    if not ctx.author.guild_permissions.administrator:
        return await ctx.send("no.")
    if targets_include_everyone(targets):
        return await ctx.send("no.")
    members = expand_targets(targets)
    if not members:
        return await ctx.send("nobody to exempt.")
    for member in members:
        db.execute(
            "INSERT OR IGNORE INTO regime_exempt (guild_id, user_id) VALUES (?, ?)", (ctx.guild.id, member.id)
        )
    db.commit()
    await ctx.send(
        f"{members[0].display_name} is exempt from the quota."
        if len(members) == 1
        else f"{len(members)} members are exempt from the quota."
    )


@regime_exempt.command(name="remove")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_exempt_remove(ctx, targets: commands.Greedy[Union[discord.Member, discord.Role]]):
    members = expand_targets(targets)
    if not members or targets_include_everyone(targets):
        return await ctx.send("nobody to remove.")
    for member in members:
        db.execute("DELETE FROM regime_exempt WHERE guild_id = ? AND user_id = ?", (ctx.guild.id, member.id))
    db.commit()
    await ctx.send(
        f"{members[0].display_name} is no longer exempt."
        if len(members) == 1
        else f"{len(members)} members are no longer exempt."
    )


@regime.command(name="sync")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def regime_sync(ctx):
    """Import recruiters whose nickname already looks like 'IGN | EU +30'."""
    imported, skipped = await sync_regime(ctx.guild)
    if not imported and not skipped:
        return await ctx.send("nothing to import. everyone with the recruiter role is already in the regime.")
    lines = []
    if imported:
        shown = ", ".join(f"{m.display_name} (+{pts})" for m, pts in imported[:15])
        more = f" and {len(imported) - 15} more" if len(imported) > 15 else ""
        lines.append(f"imported {len(imported)}: {shown}{more}")
    if skipped:
        shown = ", ".join(m.display_name for m in skipped[:15])
        more = f" and {len(skipped) - 15} more" if len(skipped) > 15 else ""
        lines.append(f"skipped {len(skipped)} with no +N in their nickname: {shown}{more}\nadd them with `?regime add @user`.")
    await ctx.send("\n".join(lines))


# ---------- ping on join ----------
background_tasks: set = set()


def setting_get(guild_id: int, key: str, default: str) -> str:
    row = db.execute(
        "SELECT value FROM settings WHERE guild_id = ? AND key = ?", (guild_id, key)
    ).fetchone()
    return row[0] if row else default


def setting_set(guild_id: int, key: str, value: str):
    db.execute(
        "INSERT INTO settings (guild_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, key) DO UPDATE SET value = excluded.value",
        (guild_id, key, value),
    )
    db.commit()


async def ping_on_join(member: discord.Member):
    """Ghost ping the member in every channel they can see, then delete each ping."""
    guild = member.guild
    me = guild.me
    skip = get_verify_channel(guild)
    channels = [
        c for c in guild.text_channels
        if c != skip and c.permissions_for(me).send_messages and c.permissions_for(member).view_channel
    ]
    for channel in channels:
        try:
            ping = await channel.send(member.mention)
            await ping.delete()
        except discord.HTTPException:
            pass
        await asyncio.sleep(0.3)


def mark_existing_rookies(guild: discord.Guild):
    """Anyone who already has the role counts as 'seen', so only brand new members get pinged."""
    role = find_role(guild, ROOKIE_ROLE_NAME)
    if not role:
        return
    for member in role.members:
        db.execute(
            "INSERT OR IGNORE INTO ping_seen (guild_id, user_id) VALUES (?, ?)", (guild.id, member.id)
        )
    db.commit()


@bot.event
async def on_member_update(before, after):
    if after.bot:
        return
    role = find_role(after.guild, ROOKIE_ROLE_NAME)
    if not role or role in before.roles or role not in after.roles:
        return

    # first time they get the role (verified by the bot or given by hand)
    cur = db.execute(
        "INSERT OR IGNORE INTO ping_seen (guild_id, user_id) VALUES (?, ?)", (after.guild.id, after.id)
    )
    db.commit()
    if cur.rowcount == 0:
        return
    if setting_get(after.guild.id, "ping_on_join", "on") != "on":
        return

    task = asyncio.create_task(ping_on_join(after))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


@bot.command(name="pingonjoin")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def pingonjoin(ctx, mode: str = None):
    if mode is None:
        state = setting_get(ctx.guild.id, "ping_on_join", "on")
        return await ctx.send(f"ping on join is **{state}**. `?pingonjoin on` / `?pingonjoin off`")
    mode = mode.lower()
    if mode not in ("on", "off"):
        return await ctx.send("use `?pingonjoin on` or `?pingonjoin off`.")
    setting_set(ctx.guild.id, "ping_on_join", mode)
    await ctx.send(f"ping on join is now **{mode}**.")


# ---------- events ----------
@bot.event
async def on_ready():
    print(f"logged in as {bot.user}")
    print(f"using rookie role name: {ROOKIE_ROLE_NAME!r} | recruiter role name: {RECRUITER_ROLE_NAME!r}")
    for guild in bot.guilds:
        try:
            imported, _ = await sync_regime(guild)
            if imported:
                print(f"regime: imported {len(imported)} from nicknames in {guild.name}")
        except Exception:
            traceback.print_exc()
    for guild in bot.guilds:
        try:
            mark_existing_rookies(guild)
        except Exception:
            traceback.print_exc()


@bot.event
async def on_member_join(member):
    if member.bot:
        return
    channel = get_verify_channel(member.guild)
    if not channel:
        print(f"verify channel not found in {member.guild.name}")
        return
    await delete_join_panel(member.guild, member.id)
    try:
        message = await channel.send(
            member.mention, embed=panel_embed(member.guild, member), view=EntryPanelView()
        )
    except discord.HTTPException as e:
        print(f"couldn't post join panel: {e!r}")
        return
    db.execute(
        "INSERT OR REPLACE INTO join_panels VALUES (?, ?, ?, ?)",
        (member.guild.id, member.id, channel.id, message.id),
    )
    db.commit()


@bot.event
async def on_member_remove(member):
    await delete_join_panel(member.guild, member.id)
    db.execute("DELETE FROM regime WHERE guild_id = ? AND user_id = ?", (member.guild.id, member.id))
    db.commit()


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    await bot.process_commands(message)

    # commands don't earn money
    if message.content.startswith(PREFIX):
        return

    user = get_user(message.guild.id, message.author.id)
    now = time.time()
    if now - user["last_earn"] >= MSG_COOLDOWN:
        db.execute(
            "UPDATE users SET balance = balance + ?, last_earn = ? WHERE guild_id = ? AND user_id = ?",
            (MSG_REWARD, now, message.guild.id, message.author.id),
        )
        db.commit()


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("no.")
    if isinstance(error, (commands.MemberNotFound, commands.RoleNotFound, commands.BadArgument)):
        return await ctx.send("couldn't find that.")
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(f"missing: `{error.param.name}`")
    if isinstance(error, commands.NoPrivateMessage):
        return await ctx.send("server only.")
    print(f"error in {ctx.command}: {error!r}")


# ---------- help ----------
@bot.command()
async def help(ctx):
    await ctx.send(
        "```\n"
        "economy\n"
        "  ?bal [@user]       balance\n"
        "  ?daily             daily coins\n"
        "  ?give @user amount send coins\n"
        "\n"
        "fun\n"
        "  ?pp ?gay ?howhot ?iq ?simp [@user]\n"
        "  ?ship @user [@user]\n"
        "\n"
        "admin\n"
        "  ?setupverify       post verify panel\n"
        "  ?checkverify       diagnose verification + ticket setup\n"
        "  ?setuptickets      post staff apps panel\n"
        "  ?pingonjoin [on|off]  ghost ping new members when verified\n"
        "  ?regime            recruiter points\n"
        "  ?regime add @user/@role [pts]  (role = everyone in it)\n"
        "  ?regime remove @user\n"
        "  ?regime points add/remove @user/@role n\n"
        "  ?regime points reset [@user/@role]   (no target = everyone)\n"
        "  ?new quota         new week: resets quota + points for everyone\n"
        "  ?regime exempt [@user/@role]   skip the quota (remove: ?regime exempt remove)\n"
        "  ?regime sync       import recruiters from +N nicknames\n"
        "  ?dmall <message>\n"
        "  ?dmrole @role <message>\n"
        "  ?nuke @user [rounds]  ghost ping everywhere\n"
        "```"
    )


# ---------- verification setup (admin only) ----------
@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setupverify(ctx):
    target = get_verify_channel(ctx.guild)
    if not target:
        return await ctx.send(f"couldn't find #{VERIFY_CHANNEL_NAME}.")

    await target.send(embed=panel_embed(ctx.guild), view=EntryPanelView())
    if target != ctx.channel:
        await ctx.send(f"posted in {target.mention}.")


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setuptickets(ctx):
    target = get_staff_apps_channel(ctx.guild)
    if not target:
        return await ctx.send(f"couldn't find #{STAFF_APPS_CHANNEL_NAME}.")
    await target.send(embed=ticket_panel_embed(ctx.guild), view=TicketPanelView())
    if target != ctx.channel:
        await ctx.send(f"posted in {target.mention}.")


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def checkverify(ctx):
    """Shows what's wrong with the verification setup."""
    g, me = ctx.guild, ctx.guild.me
    rookie = find_role(g, ROOKIE_ROLE_NAME)
    recruiter_role = find_role(g, RECRUITER_ROLE_NAME)
    verify_ch = get_verify_channel(g)
    welcome_ch = await get_welcome_channel(g)

    def tick(ok):
        return "ok " if ok else "BAD"

    lines = [
        f"{tick(verify_ch)} verify channel: {verify_ch.name if verify_ch else 'not found'}",
        f"{tick(welcome_ch)} welcome channel: {welcome_ch.name if welcome_ch else 'not found (set WELCOME_CHANNEL_ID)'}",
        f"{tick(recruiter_role)} recruiter role: "
        + (f"{recruiter_role.name} ({len(get_recruiters_all(g))} members)" if recruiter_role else f"'{RECRUITER_ROLE_NAME}' not found"),
        f"{tick(rookie)} verified role: " + (rookie.name if rookie else f"'{ROOKIE_ROLE_NAME}' not found"),
        f"{tick(me.guild_permissions.manage_roles)} bot has Manage Roles",
        f"{tick(me.guild_permissions.manage_nicknames)} bot has Manage Nicknames",
    ]
    if rookie:
        lines.append(f"{tick(rookie < me.top_role)} bot's top role ({me.top_role.name}) is above {rookie.name}")
    for name in INFO_CHANNELS:
        lines.append(f"{tick(find_channel(g, name))} channel {name}")
    unverified = find_unverified_role(g)
    lines.append(
        f"{tick(unverified)} unverified role: "
        + (f"{unverified.name} (bot above it: {'yes' if unverified < me.top_role else 'NO'})" if unverified else "not found (nothing to remove)")
    )
    apps_ch = get_staff_apps_channel(g)
    ticket_role = find_role(g, TICKET_ROLE_NAME)
    lines.append(f"{tick(apps_ch)} staff apps channel: {apps_ch.name if apps_ch else 'not found'}")
    lines.append(f"{tick(ticket_role)} ticket role: {ticket_role.name if ticket_role else repr(TICKET_ROLE_NAME) + ' not found'}")
    lines.append(f"{tick(me.guild_permissions.manage_channels)} bot has Manage Channels")
    if ticket_role:
        pingable = ticket_role.mentionable or me.guild_permissions.mention_everyone
        lines.append(f"{tick(pingable)} ticket role can be pinged (make it mentionable or give the bot Mention Everyone)")
    lines.append(f"ok  ping on join: {setting_get(g.id, 'ping_on_join', 'on')}")
    blocked = [m for m in get_recruiters_all(g) if m.id == g.owner_id or m.top_role >= me.top_role]
    lines.append(
        f"{tick(not blocked)} recruiters the bot can't rename: {len(blocked)}"
        + (" (" + ", ".join(m.display_name for m in blocked[:5]) + ")" if blocked else "")
    )
    lines.append("note: nicknames can't be changed for the server owner or anyone above the bot's role.")
    await ctx.send("```\n" + "\n".join(lines) + "\n```")


# ---------- mass DM (admin only) ----------
dm_running = False


async def run_mass_dm(ctx, members, text):
    global dm_running

    if dm_running:
        return await ctx.send("a dm run is already going.")

    targets = [m for m in members if not m.bot]
    if not targets:
        return await ctx.send("nobody to dm.")

    eta = round(len(targets) * (DM_DELAY + 0.75) / 60, 1)
    await ctx.send(f"{len(targets)} people, ~{eta} min. type `confirm` to send. anything else cancels.")

    def check(m):
        return m.author == ctx.author and m.channel == ctx.channel

    try:
        reply = await bot.wait_for("message", check=check, timeout=30)
    except asyncio.TimeoutError:
        return await ctx.send("timed out. nothing sent.")

    if reply.content.strip().lower() != "confirm":
        return await ctx.send("cancelled.")

    dm_running = True
    sent = 0
    failed = 0
    stopped_early = False

    try:
        for member in targets:
            try:
                await member.send(f"{text}\n\n*sent from {ctx.guild.name}*")
                sent += 1
            except discord.Forbidden:
                failed += 1
            except discord.HTTPException as e:
                failed += 1
                if e.code == 40003:  # opening DMs too fast
                    stopped_early = True
                    break
            await asyncio.sleep(DM_DELAY + random.uniform(0, 1.5))
    finally:
        dm_running = False

    skipped = len(targets) - sent - failed
    msg = f"done. sent: {sent}, failed: {failed}"
    if stopped_early:
        msg += f", not attempted: {skipped}. discord told me to slow down, so i stopped."
    await ctx.send(msg)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def dmall(ctx, *, message: str):
    await run_mass_dm(ctx, ctx.guild.members, message)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def dmrole(ctx, role: discord.Role, *, message: str):
    await run_mass_dm(ctx, role.members, message)


# ---------- ghost ping (admin only) ----------
nuke_running = False


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def nuke(ctx, member: discord.Member, rounds: int = 1):
    global nuke_running

    if nuke_running:
        return await ctx.send("a nuke is already running.")
    if member.bot:
        return await ctx.send("no.")

    rounds = max(1, min(rounds, 5))
    me = ctx.guild.me
    channels = [
        c for c in ctx.guild.text_channels
        if c.permissions_for(me).send_messages and c.permissions_for(member).view_channel
    ]
    if not channels:
        return await ctx.send("no channels to hit.")

    await ctx.send(
        f"{len(channels)} channels x{rounds} on {member.display_name}. "
        "type `confirm` to send. anything else cancels."
    )

    def check(m):
        return m.author == ctx.author and m.channel == ctx.channel

    try:
        reply = await bot.wait_for("message", check=check, timeout=30)
    except asyncio.TimeoutError:
        return await ctx.send("timed out.")
    if reply.content.strip().lower() != "confirm":
        return await ctx.send("cancelled.")

    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    nuke_running = True
    hit = 0
    failed = 0
    try:
        for _ in range(rounds):
            for channel in channels:
                try:
                    ping = await channel.send(member.mention)
                    await ping.delete()
                    hit += 1
                except discord.HTTPException:
                    failed += 1
                await asyncio.sleep(0.4)
    finally:
        nuke_running = False

    await ctx.send(f"done. pinged: {hit}, failed: {failed}.", delete_after=10)


# ---------- economy ----------
@bot.command(aliases=["balance"])
@commands.guild_only()
async def bal(ctx, member: discord.Member = None):
    member = member or ctx.author
    user = get_user(ctx.guild.id, member.id)
    await ctx.send(f"{member.display_name}: {user['balance']} coins")


@bot.command()
@commands.guild_only()
async def daily(ctx):
    user = get_user(ctx.guild.id, ctx.author.id)
    now = time.time()
    wait = 86400 - (now - user["last_daily"])
    if wait > 0:
        hours, rem = divmod(int(wait), 3600)
        return await ctx.send(f"not yet. {hours}h {rem // 60}m left.")
    db.execute(
        "UPDATE users SET balance = balance + ?, last_daily = ? WHERE guild_id = ? AND user_id = ?",
        (DAILY_REWARD, now, ctx.guild.id, ctx.author.id),
    )
    db.commit()
    await ctx.send(f"+{DAILY_REWARD} coins.")


@bot.command()
@commands.guild_only()
async def give(ctx, member: discord.Member, amount: int):
    if member.bot or member == ctx.author:
        return await ctx.send("no.")
    if amount <= 0:
        return await ctx.send("positive numbers only.")
    if get_user(ctx.guild.id, ctx.author.id)["balance"] < amount:
        return await ctx.send("you don't have that much.")
    add_balance(ctx.guild.id, ctx.author.id, -amount)
    add_balance(ctx.guild.id, member.id, amount)
    await ctx.send(f"sent {amount} coins to {member.display_name}.")


# ---------- fun ----------
@bot.command()
async def pp(ctx, member: discord.Member = None):
    member = member or ctx.author
    size = random.randint(0, 15)
    note = "unfortunate." if size <= 2 else "average." if size <= 8 else "ok."
    await ctx.send(f"{member.display_name}: 8{'=' * size}D\n{note}")


@bot.command()
async def gay(ctx, member: discord.Member = None):
    member = member or ctx.author
    await ctx.send(f"{member.display_name} is {random.randint(0, 100)}% gay.")


@bot.command()
async def ship(ctx, first: discord.Member, second: discord.Member = None):
    second = second or ctx.author
    pct = random.randint(0, 100)
    if pct < 20:
        line = "no."
    elif pct < 50:
        line = "unlikely."
    elif pct < 80:
        line = "could work. probably won't."
    else:
        line = "fine. get a room."
    await ctx.send(f"{first.display_name} + {second.display_name} = {pct}%\n{line}")


@bot.command()
async def howhot(ctx, member: discord.Member = None):
    member = member or ctx.author
    await ctx.send(f"{member.display_name} is {random.randint(0, 100)}% hot.")


@bot.command()
async def iq(ctx, member: discord.Member = None):
    member = member or ctx.author
    score = random.randint(40, 160)
    note = "concerning." if score < 80 else "fine." if score < 120 else "suspicious."
    await ctx.send(f"{member.display_name}'s iq: {score}. {note}")


@bot.command()
async def simp(ctx, member: discord.Member = None):
    member = member or ctx.author
    await ctx.send(f"{member.display_name} is {random.randint(0, 100)}% simp.")


bot.run(TOKEN)
