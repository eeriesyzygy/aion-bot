import asyncio
import copy
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

# ===================== НАСТРОЙКИ =====================
TOKEN = os.getenv("DISCORD_TOKEN")
DATA_FILE = "bot_data.json"
TZ = ZoneInfo("Europe/Moscow")  # в каком поясе регистратор вводит время
PARTY_SIZE = 5
REGISTRAR_ROLE = "Регистратор"  # кто может создавать сборы и менять список боссов
PING_ROLE = "Состав"            # роль, которую бот пингует при сборе
ANY = "any"                     # служебный ключ для слота «Любой»

DEFAULT_BOSSES = {
    "Рудра (Abyssal Forge)":   {"size": 10, "type": "Святилище",         "comp": ""},
    "Лудра (Abyssal Forge)":   {"size": 10, "type": "Святилище",         "comp": ""},
    "Muspel's Holy Grail":     {"size": 10, "type": "Святилище",         "comp": ""},
    "Dying Dramata's Nest":    {"size": 5,  "type": "Экспедиция",        "comp": ""},
    "Cradle of Nihility":      {"size": 5,  "type": "Экспедиция",        "comp": ""},
    "Submerged Life Temple":   {"size": 5,  "type": "Трансцендентность", "comp": ""},
    "Eracus Ruins":            {"size": 5,  "type": "Трансцендентность", "comp": ""},
}
# ======================================================

lock = asyncio.Lock()
data = {
    "bosses": copy.deepcopy(DEFAULT_BOSSES),
    "roles": [],    # id боевых Discord-ролей (классы / роли в пачке)
    "panels": [],   # где висят панели выбора боссов
    "raids": {},    # активные сборы (ключ: id сообщения)
}


def load():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            data.update(json.load(f))


def save():
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def is_registrar(member):
    return member.guild_permissions.administrator or any(
        r.name == REGISTRAR_ROLE for r in member.roles)


def class_role_ids(member):
    ids = set(data["roles"])
    return [str(r.id) for r in member.roles if str(r.id) in ids]


# ---------------- Разбор ввода регистратора ----------------
def parse_time(text):
    text = text.strip()
    now = datetime.now(TZ)
    try:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
        if m:
            dt = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(\d{1,2}):(\d{2})", text)
        if m:
            year = int(m[3]) if m[3] else now.year
            dt = datetime(year, int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=TZ)
            if not m[3] and dt < now:
                dt = dt.replace(year=year + 1)
            return dt
    except ValueError:
        return None
    return None


def parse_composition(text, guild):
    names = {}
    for rid in data["roles"]:
        role = guild.get_role(int(rid))
        if role:
            names[role.name.lower()] = rid
    if not names:
        return None, "Сначала админ должен добавить боевые роли командой /role_add."
    slots = {}
    for part in re.split(r"[,;\n]+", text):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(.+?)\s*[:=×]?\s*(\d+)", part)
        name, cnt = (m[1].strip(), int(m[2])) if m else (part, 1)
        low = name.lower()
        key = ANY if low in ("любой", "любые", "any") else names.get(low)
        if key is None:
            known = ", ".join(guild.get_role(int(r)).name for r in names.values()) + ", Любой"
            return None, f"Не знаю роль «{name}». Доступные: {known}"
        if cnt > 0:
            slots[key] = slots.get(key, 0) + cnt
    total = sum(slots.values())
    if total > PARTY_SIZE:
        return None, f"В пачке {PARTY_SIZE} мест, а в составе указано {total}."
    if total < PARTY_SIZE:
        slots[ANY] = slots.get(ANY, 0) + PARTY_SIZE - total
    if ANY in slots:
        slots[ANY] = slots.pop(ANY)  # «Любой» всегда в конце
    return slots, None


# ---------------- Логика записи ----------------
def remove_user(raid, uid):
    for party in raid["parties"]:
        for lst in party.values():
            lst[:] = [e for e in lst if e["u"] != uid]


def try_join(raid, uid, role):
    """role — id боевой роли. Возвращает None при успехе или текст ошибки."""
    backup = copy.deepcopy(raid["parties"])
    remove_user(raid, uid)
    for key in (role, ANY):  # сначала своё место, потом «Любой»
        if key not in raid["slots"]:
            continue
        cap = raid["slots"][key]
        for party in raid["parties"]:
            lst = party.setdefault(key, [])
            if len(lst) < cap:
                lst.append({"u": uid, "r": role})
                return None
    raid["parties"] = backup
    return "Для этой роли свободных мест нет."


def build_embed(raid):
    taken = sum(len(l) for p in raid["parties"] for l in p.values())
    lines = [
        f"🕒 <t:{raid['ts']}:F> (<t:{raid['ts']}:R>)",
        f"👤 Организатор: <@{raid['author']}>",
        f"👥 Нужно человек: **{raid['size']}**",
    ]
    if raid.get("comment"):
        lines.append(f"📝 {raid['comment']}")
    embed = discord.Embed(
        title=f"⚔️ Сбор: {raid['boss']}",
        description="\n".join(lines),
        color=discord.Color.red() if raid["closed"] else discord.Color.green(),
    )
    for i, party in enumerate(raid["parties"], 1):
        out = []
        for key, cap in raid["slots"].items():
            entries = party.get(key, [])
            for j in range(cap):
                if j < len(entries):
                    e = entries[j]
                    out.append(f"<@{e['u']}> — <@&{e['r']}>" if key == ANY
                               else f"<@&{key}>: <@{e['u']}>")
                else:
                    out.append(f"{'Любой' if key == ANY else f'<@&{key}>'}: —")
        embed.add_field(name=f"Пачка {i}", value="\n".join(out), inline=True)
    footer = f"Записано {taken}/{raid['size']}"
    if raid["closed"]:
        footer += " • сбор закрыт"
    embed.set_footer(text=footer)
    return embed


# ---------------- Сообщение сбора ----------------
class RoleChoiceView(discord.ui.View):
    """Если у человека несколько боевых ролей, он выбирает, за кого идёт."""

    def __init__(self, message, role_ids, guild):
        super().__init__(timeout=60)
        self.message = message
        for rid in role_ids:
            role = guild.get_role(int(rid))
            btn = discord.ui.Button(label=role.name if role else rid)
            btn.callback = self.make_callback(rid)
            self.add_item(btn)

    def make_callback(self, rid):
        async def callback(interaction: discord.Interaction):
            async with lock:
                raid = data["raids"].get(str(self.message.id))
                if not raid or raid["closed"]:
                    return await interaction.response.edit_message(content="Сбор закрыт.", view=None)
                err = try_join(raid, interaction.user.id, rid)
                if err:
                    return await interaction.response.edit_message(content=err, view=None)
                save()
                await self.message.edit(embed=build_embed(raid))
            await interaction.response.edit_message(content="Ты записан ✅", view=None)
        return callback


class RaidView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Записаться", style=discord.ButtonStyle.success, emoji="✅", custom_id="raid:join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with lock:
            raid = data["raids"].get(str(interaction.message.id))
            if not raid or raid["closed"]:
                return await interaction.response.send_message("Сбор закрыт.", ephemeral=True)
            roles = class_role_ids(interaction.user)
            if not roles:
                return await interaction.response.send_message(
                    "У тебя нет боевой роли. Обратись к администрации.", ephemeral=True)
            if len(roles) > 1:
                return await interaction.response.send_message(
                    "За кого идёшь?",
                    view=RoleChoiceView(interaction.message, roles, interaction.guild),
                    ephemeral=True)
            err = try_join(raid, interaction.user.id, roles[0])
            if err:
                return await interaction.response.send_message(err, ephemeral=True)
            save()
            await interaction.response.edit_message(embed=build_embed(raid))

    @discord.ui.button(label="Выйти", style=discord.ButtonStyle.secondary, emoji="🚪", custom_id="raid:leave")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with lock:
            raid = data["raids"].get(str(interaction.message.id))
            if not raid or raid["closed"]:
                return await interaction.response.send_message("Сбор закрыт.", ephemeral=True)
            remove_user(raid, interaction.user.id)
            save()
            await interaction.response.edit_message(embed=build_embed(raid))

    @discord.ui.button(label="Закрыть сбор", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="raid:close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with lock:
            raid = data["raids"].get(str(interaction.message.id))
            if not raid:
                return await interaction.response.send_message("Сбор не найден.", ephemeral=True)
            if interaction.user.id != raid["author"] and not is_registrar(interaction.user):
                return await interaction.response.send_message(
                    "Закрыть может только организатор.", ephemeral=True)
            raid["closed"] = True
            save()
            await interaction.response.edit_message(embed=build_embed(raid), view=None)


# ---------------- Создание сбора ----------------
class RaidModal(discord.ui.Modal):
    def __init__(self, boss_name, boss):
        super().__init__(title=f"Сбор: {boss_name}"[:45])
        self.boss_name = boss_name
        self.boss = boss
        self.when = discord.ui.TextInput(
            label="Время (20:00 или 07.12 20:00)", placeholder="20:00", max_length=20)
        self.comp = discord.ui.TextInput(
            label=f"Роли на одну пачку (всего {PARTY_SIZE})",
            default=boss.get("comp") or f"Любой {PARTY_SIZE}",
            placeholder="Целитель 1, Храмовник 1, Любой 3",
            max_length=200)
        self.comment = discord.ui.TextInput(
            label="Комментарий (необязательно)", required=False, max_length=200)
        for item in (self.when, self.comp, self.comment):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        dt = parse_time(self.when.value)
        if not dt:
            return await interaction.response.send_message(
                "Не понял время. Пример: `20:00` или `07.12 20:00`.", ephemeral=True)
        slots, err = parse_composition(self.comp.value, interaction.guild)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)

        size = self.boss["size"]
        raid = {
            "boss": self.boss_name,
            "size": size,
            "author": interaction.user.id,
            "ts": int(dt.timestamp()),
            "comment": self.comment.value.strip(),
            "closed": False,
            "slots": slots,
            "parties": [{k: [] for k in slots} for _ in range(max(1, size // PARTY_SIZE))],
        }
        roles = class_role_ids(interaction.user)
        if roles:  # организатор сразу занимает своё место
            try_join(raid, interaction.user.id, roles[0])

        ping = discord.utils.get(interaction.guild.roles, name=PING_ROLE)
        content = f"{ping.mention + ' ' if ping else ''}Собираем на **{self.boss_name}**!"
        await interaction.response.send_message(
            content=content, embed=build_embed(raid), view=RaidView(),
            allowed_mentions=discord.AllowedMentions(roles=True))
        msg = await interaction.original_response()
        async with lock:
            data["raids"][str(msg.id)] = raid
            save()
        try:  # сбросить выбранный пункт в списке панели
            if interaction.message:
                await interaction.message.edit(view=PanelView())
        except Exception:
            pass


# ---------------- Панель выбора боссов ----------------
class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        groups = {}
        for name, b in data["bosses"].items():
            groups.setdefault(b["type"], []).append(name)
        for typ, names in list(groups.items())[:5]:  # у Discord максимум 5 списков
            select = discord.ui.Select(
                placeholder=f"{typ}…",
                custom_id=f"pick:{typ}"[:100],
                options=[
                    discord.SelectOption(
                        label=n[:100], value=n,
                        description=f"{data['bosses'][n]['size']} чел.")
                    for n in names[:25]
                ],
            )
            select.callback = self.on_pick
            self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        name = interaction.data["values"][0]
        boss = data["bosses"].get(name)
        if not boss:
            return await interaction.response.send_message("Этого босса уже нет в списке.", ephemeral=True)
        if not is_registrar(interaction.user):
            return await interaction.response.send_message(
                f"Создавать сборы может только роль «{REGISTRAR_ROLE}».", ephemeral=True)
        await interaction.response.send_modal(RaidModal(name, boss))


async def refresh_panels():
    view = PanelView()
    if view.children:
        bot.add_view(view)
    for p in list(data["panels"]):
        try:
            channel = bot.get_channel(p["channel"]) or await bot.fetch_channel(p["channel"])
            msg = await channel.fetch_message(p["message"])
            await msg.edit(view=view if view.children else None)
        except discord.NotFound:
            data["panels"].remove(p)
        except discord.HTTPException:
            pass
    save()


# ---------------- Бот и команды ----------------
class Bot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.default())

    async def setup_hook(self):
        load()
        panel_view = PanelView()
        if panel_view.children:
            self.add_view(panel_view)
        self.add_view(RaidView())
        await self.tree.sync()


bot = Bot()


@bot.tree.command(name="panel", description="Отправить панель выбора боссов в этот канал")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def panel(interaction: discord.Interaction):
    view = PanelView()
    if not view.children:
        return await interaction.response.send_message("Список боссов пуст. Добавь через /boss_add.", ephemeral=True)
    embed = discord.Embed(
        title="📋 Сбор на боссов и данжи",
        description="Регистратор, выбери босса из списка, укажи время и состав.",
        color=discord.Color.blurple())
    msg = await interaction.channel.send(embed=embed, view=view)
    data["panels"].append({"channel": msg.channel.id, "message": msg.id})
    save()
    await interaction.response.send_message("Панель отправлена ✅", ephemeral=True)


@bot.tree.command(name="boss_add", description="Добавить или изменить босса / данж")
@app_commands.guild_only()
@app_commands.rename(name="название", size="человек", typ="тип", comp="состав")
@app_commands.describe(
    name="Название босса или данжа",
    size="Сколько человек нужно (кратно 5: 5, 10, 15...)",
    typ="Группа в списке, например: Святилище, Экспедиция, Босс",
    comp="Состав пачки по умолчанию, например: Целитель 1, Любой 4 (необязательно)")
async def boss_add(interaction: discord.Interaction, name: str, size: int, typ: str, comp: str = ""):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    if size <= 0 or size % PARTY_SIZE:
        return await interaction.response.send_message(
            f"Число человек должно быть кратно {PARTY_SIZE}.", ephemeral=True)
    if len(name) > 90 or len(typ) > 40:
        return await interaction.response.send_message("Слишком длинное название или тип.", ephemeral=True)
    async with lock:
        data["bosses"][name] = {"size": size, "type": typ, "comp": comp}
        save()
    await refresh_panels()
    await interaction.response.send_message(f"✅ «{name}» ({size} чел., {typ}) сохранён.", ephemeral=True)


async def boss_autocomplete(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=n, value=n)
            for n in data["bosses"] if current.lower() in n.lower()][:25]


@bot.tree.command(name="boss_remove", description="Удалить босса / данж из списка")
@app_commands.guild_only()
@app_commands.rename(name="название")
@app_commands.autocomplete(name=boss_autocomplete)
async def boss_remove(interaction: discord.Interaction, name: str):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    async with lock:
        if name not in data["bosses"]:
            return await interaction.response.send_message("Такого нет в списке.", ephemeral=True)
        del data["bosses"][name]
        save()
    await refresh_panels()
    await interaction.response.send_message(f"🗑 «{name}» удалён.", ephemeral=True)


@bot.tree.command(name="boss_list", description="Показать список боссов и данжей")
@app_commands.guild_only()
async def boss_list(interaction: discord.Interaction):
    groups = {}
    for name, b in data["bosses"].items():
        groups.setdefault(b["type"], []).append(f"• {name} — {b['size']} чел.")
    text = "\n\n".join(f"**{t}**\n" + "\n".join(v) for t, v in groups.items()) or "Список пуст."
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(name="role_add", description="Сделать Discord-роль боевой (классом / ролью в пачке)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def role_add(interaction: discord.Interaction, role: discord.Role):
    async with lock:
        if str(role.id) not in data["roles"]:
            data["roles"].append(str(role.id))
            save()
    await interaction.response.send_message(f"✅ {role.name} теперь боевая роль.", ephemeral=True)


@bot.tree.command(name="role_remove", description="Убрать роль из боевых")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def role_remove(interaction: discord.Interaction, role: discord.Role):
    async with lock:
        if str(role.id) in data["roles"]:
            data["roles"].remove(str(role.id))
            save()
    await interaction.response.send_message(f"🗑 {role.name} убрана из боевых.", ephemeral=True)


@bot.event
async def on_ready():
    print(f"Бот запущен как {bot.user}")


bot.run(TOKEN)
