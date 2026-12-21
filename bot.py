import asyncio
import os
import random
import re
import sqlite3
import time

import discord
from discord.ext import commands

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
COLOR = discord.Color(0x2B2D31)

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
        self.add_dynamic_items(ReviewButton)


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


def get_recruiters(guild: discord.Guild) -> list[discord.Member]:
    role = find_role(guild, RECRUITER_ROLE_NAME)
    if not role:
        return []
    members = sorted((m for m in role.members if not m.bot), key=lambda m: m.display_name.lower())
    return members[:25]  # discord dropdown limit


async def get_welcome_channel(guild: discord.Guild):
    if WELCOME_CHANNEL_ID:
        channel = guild.get_channel(WELCOME_CHANNEL_ID)
        if channel:
            return channel
    match = re.search(r"discord(?:\.gg|(?:app)?\.com/invite)/([A-Za-z0-9-]+)", WELCOME_INVITE_URL)
    if match:
        try:
            for invite in await guild.invites():
                if invite.code == match.group(1) and isinstance(invite.channel, discord.abc.GuildChannel):
                    channel = guild.get_channel(invite.channel.id)
                    if isinstance(channel, discord.TextChannel):
                        return channel
        except discord.Forbidden:
            pass
    return guild.system_channel


async def post_welcome(member: discord.Member, recruiter: discord.Member) -> bool:
    channel = await get_welcome_channel(member.guild)
    if not channel:
        return False
    links = []
    for name in INFO_CHANNELS:
        found = find_channel(member.guild, name)
        links.append(found.mention if found else f"#{name}")
    text = (
        f"welcome {member.mention}, you're now **{ROOKIE_ROLE_NAME}**.\n\n"
        + "\n".join(links)
        + f"\n\n-# recruited by {recruiter.display_name}"
    )
    try:
        await channel.send(text)
    except discord.HTTPException:
        return False
    return True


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

        async def close(note: str):
            await interaction.edit_original_response(
                content=f"{interaction.message.content}\n\n-# {note}", view=None
            )

        if self.action == "ignore":
            done = set_status(*key, "pending", "ignored")
            return await close("ignored." if done else "this request is no longer active.")

        guild = bot.get_guild(self.guild_id)
        if not guild:
            return await close("i'm not in that server anymore.")

        recruiter = guild.get_member(interaction.user.id)
        if not recruiter or recruiter not in get_recruiters_all(guild):
            return await close("you no longer have the recruiter role.")

        member = guild.get_member(self.user_id)
        if not member:
            return await close("they left the server.")

        role = find_role(guild, ROOKIE_ROLE_NAME)
        if not role:
            return await interaction.followup.send(f"role **{ROOKIE_ROLE_NAME}** not found. tell an admin.")

        if not set_status(*key, "pending", "verified"):
            return await close("this request is no longer active.")

        try:
            await member.add_roles(role, reason=f"verified by {recruiter}")
        except discord.HTTPException:
            set_status(*key, "verified", "pending")  # let them retry
            return await interaction.followup.send(
                "couldn't give the role. ask an admin to move the bot's role above it, then press verify again."
            )

        posted = await post_welcome(member, recruiter)
        await close("verified." if posted else "verified. (welcome message couldn't be posted)")

        try:
            await member.send(f"you've been verified in **{guild.name}**.")
        except discord.HTTPException:
            pass


def get_recruiters_all(guild: discord.Guild) -> list[discord.Member]:
    role = find_role(guild, RECRUITER_ROLE_NAME)
    return role.members if role else []


# ---------- intake ----------
class RecruiterSelect(discord.ui.Select):
    def __init__(self, recruiters, intake):
        super().__init__(
            placeholder="select your recruiter",
            options=[discord.SelectOption(label=m.display_name[:100], value=str(m.id)) for m in recruiters],
        )
        self.intake = intake

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild, user = interaction.guild, interaction.user

        async def reply(text: str, keep_menu: bool = False):
            await interaction.edit_original_response(content=text, view=self.view if keep_menu else None)

        row = db.execute(
            "SELECT status, requested_at FROM verifications WHERE guild_id = ? AND user_id = ?",
            (guild.id, user.id),
        ).fetchone()
        if row and row[0] in ("pending", "ignored") and time.time() - (row[1] or 0) < REQUEST_COOLDOWN:
            return await reply("you already sent a request. wait a few minutes before trying again.")

        recruiter = guild.get_member(int(self.values[0]))
        if not recruiter or recruiter not in get_recruiters_all(guild):
            return await reply("they're not a recruiter anymore. pick someone else.", keep_menu=True)

        # save before sending so the buttons work the moment the DM lands
        save_request(guild.id, user.id, recruiter.id, self.intake)

        view = discord.ui.View(timeout=None)
        view.add_item(ReviewButton("verify", guild.id, user.id))
        view.add_item(ReviewButton("ignore", guild.id, user.id))

        details = "\n".join(
            f"{label}: {discord.utils.escape_markdown(self.intake[key])}"
            for label, key in (("ign", "ign"), ("region", "region"), ("tier", "tier"))
        )
        try:
            await recruiter.send(
                f"**verification request** · {guild.name}\n"
                f"{user.mention} ({discord.utils.escape_markdown(user.name)}) says you recruited them.\n\n{details}",
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            set_status(guild.id, user.id, recruiter.id, "pending", "failed")
            return await reply(
                "couldn't dm them. ask them to open their dms, or pick someone else.", keep_menu=True
            )

        await reply(f"sent to {recruiter.display_name}. you'll get the role once they verify you.")


class IntakeModal(discord.ui.Modal, title="Verification"):
    ign = discord.ui.TextInput(label="IGN", max_length=32)
    region = discord.ui.TextInput(label="Region", placeholder="NA / EU / AS / SA / AU / AF", max_length=24)
    tier = discord.ui.TextInput(label="Tier", placeholder="e.g. HT4, or none", max_length=32)

    async def on_submit(self, interaction: discord.Interaction):
        recruiters = [m for m in get_recruiters(interaction.guild) if m != interaction.user]
        if not recruiters:
            return await interaction.response.send_message(
                "no recruiters available. message an admin.", ephemeral=True
            )
        intake = {
            "ign": self.ign.value.strip(),
            "region": self.region.value.strip(),
            "tier": self.tier.value.strip(),
        }
        view = discord.ui.View(timeout=240)
        view.add_item(RecruiterSelect(recruiters, intake))
        await interaction.response.send_message("who recruited you?", view=view, ephemeral=True)


class EntryPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.secondary, custom_id="clan_entry_panel_btn")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("server only.", ephemeral=True)
        role = find_role(interaction.guild, ROOKIE_ROLE_NAME)
        if role and role in interaction.user.roles:
            return await interaction.response.send_message("you're already verified.", ephemeral=True)
        await interaction.response.send_modal(IntakeModal())


# ---------- events ----------
@bot.event
async def on_ready():
    print(f"logged in as {bot.user}")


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
        "  ?dmall <message>\n"
        "  ?dmrole @role <message>\n"
        "```"
    )


# ---------- verification setup (admin only) ----------
@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setupverify(ctx):
    target = ctx.guild.get_channel(VERIFY_CHANNEL_ID) or find_channel(ctx.guild, VERIFY_CHANNEL_NAME)
    if not isinstance(target, discord.TextChannel):
        return await ctx.send(f"couldn't find #{VERIFY_CHANNEL_NAME}.")

    embed = discord.Embed(
        title="verification",
        description="press verify, answer three questions, pick your recruiter.",
        color=COLOR,
    )
    await target.send(embed=embed, view=EntryPanelView())
    if target != ctx.channel:
        await ctx.send(f"posted in {target.mention}.")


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
