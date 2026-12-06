import asyncio
import copy
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

# ===================== НАСТРОЙКИ =====================
TOKEN = os.getenv("DISCORD_TOKEN")
DATA_FILE = "bot_data.json"
TZ = ZoneInfo("Europe/Moscow")  # в каком поясе регистратор вводит время
PARTY_SIZE = 5
MAX_SUBS = 10
MAX_TYPES = 5                   # максимум категорий в панели (ограничение Discord)
MAX_PER_TYPE = 25               # максимум боссов в одной категории (ограничение Discord)
REGISTRAR_ROLE = "Регистратор"  # кто может создавать сборы и менять список боссов
PING_ROLE = "Состав"            # роль, которую бот пингует при сборе
ANY = "any"                     # служебный ключ для слота «Любой»

# За сколько минут до начала напоминать участникам (0 = в момент начала)
REMINDER_OFFSETS = [15, 0]
REMINDER_GRACE = 120            # секунд: если окно напоминания пропущено дольше, не отправляем

# Стартовый список. Дальше боссов можно добавлять и менять командами /boss_add и /boss_rename
DEFAULT_BOSSES = {
    "Рудра Легкая":           {"size": 10, "type": "Священные земли", "comp": ""},
    "Рудра Средняя":          {"size": 10, "type": "Священные земли", "comp": ""},
    "Рудра Хард":             {"size": 10, "type": "Священные земли", "comp": ""},
    "Пудж":                   {"size": 10, "type": "Священные земли", "comp": ""},
    "Рудра (Abyssal Forge)":  {"size": 10, "type": "Священные земли", "comp": ""},
    "Лудра (Abyssal Forge)":  {"size": 10, "type": "Священные земли", "comp": ""},
    "Muspel's Holy Grail":    {"size": 10, "type": "Священные земли", "comp": ""},
}
# ======================================================

lock = asyncio.Lock()
data = {
    "ver": 2,
    "bosses": copy.deepcopy(DEFAULT_BOSSES),
    "roles": [],    # id боевых Discord-ролей (классы / роли в пачке)
    "panels": [],   # где висят панели выбора боссов
    "raids": {},    # активные сборы (ключ: id сообщения)
}


def migrate_raids():
    """Приводит старые сборы к новому формату (состав у каждой пачки свой)."""
    for raid in data["raids"].values():
        if "slots" in raid:
            slots = raid.pop("slots")
            raid["parties"] = [{"slots": dict(slots), "m": p} for p in raid["parties"]]
        raid.setdefault("subs", {"cap": 0, "list": []})


def migrate_bosses(old_ver):
    """Разовая чистка списка (срабатывает один раз при переходе на эту версию).
    После первого запуска этот блок можно удалить."""
    if old_ver >= 2:
        return False
    bosses = data["bosses"]
    for name in list(bosses):
        b = bosses[name]
        if b["type"] in ("Экспедиция", "Трансцендентность"):
            del bosses[name]
        elif b["type"] == "Святилище":
            b["type"] = "Священные земли"
    for name, b in DEFAULT_BOSSES.items():
        bosses.setdefault(name, copy.deepcopy(b))
    data["ver"] = 2
    return True


def load():
    """Возвращает True, если список боссов изменился и панели надо обновить."""
    old_ver = 2
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        old_ver = loaded.get("ver", 1)
        data.update(loaded)
    migrate_raids()
    changed = migrate_bosses(old_ver)
    if changed:
        save()
    return changed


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
# разделители между часами и минутами: двоеточие, ;  .  ,  -  пробел
TIME_SEP = r"[:;.,\-：\s]"


def parse_time(text):
    text = text.strip()
    now = datetime.now(TZ)
    try:
        # дата + время: 07.12 20:00, 07.12.2026 20;00, 07.12 20 00
        m = re.fullmatch(
            r"(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?\s+(\d{1,2})\s*" + TIME_SEP + r"?\s*(\d{2})",
            text)
        if m:
            year = int(m[3]) if m[3] else now.year
            dt = datetime(year, int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=TZ)
            if not m[3] and dt < now:
                dt = dt.replace(year=year + 1)
            return dt
        # только время: 20:00, 20;00, 20 00, 20.00, 20,00, 20-00, 2000
        m = re.fullmatch(r"(\d{1,2})\s*" + TIME_SEP + r"?\s*(\d{2})", text)
        if m:
            dt = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt
    except ValueError:
        return None
    return None


def role_names(guild):
    names = {}
    for rid in data["roles"]:
        role = guild.get_role(int(rid))
        if role:
            names[role.name.lower()] = rid
    return names


def parse_party(text, names, guild, num):
    """Одна строка = состав одной пачки. Возвращает (slots, ошибка)."""
    text = re.sub(r"^\s*пачка\s*\d+\s*[:\-–.]?\s*", "", text, flags=re.I)
    slots = {}
    for part in re.split(r"[,;]+", text):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(.+?)\s*[:=×]?\s*(\d+)", part)
        name, cnt = (m[1].strip(), int(m[2])) if m else (part, 1)
        low = name.lower()
        key = ANY if low in ("любой", "любые", "any") else names.get(low)
        if key is None:
            known = ", ".join(guild.get_role(int(r)).name for r in names.values()) + ", Любой"
            return None, f"Пачка {num}: не знаю роль «{name}». Доступные: {known}"
        if cnt > 0:
            slots[key] = slots.get(key, 0) + cnt
    total = sum(slots.values())
    if total > PARTY_SIZE:
        return None, f"Пачка {num}: в пачке {PARTY_SIZE} мест, а указано {total}."
    if total < PARTY_SIZE:
        slots[ANY] = slots.get(ANY, 0) + PARTY_SIZE - total
    if ANY in slots:
        slots[ANY] = slots.pop(ANY)  # «Любой» всегда в конце
    return slots, None


def parse_all(text, guild, n_parties):
    names = role_names(guild)
    if not names:
        return None, "Сначала админ должен добавить боевые роли командой /role_add."
    lines = text.splitlines()
    if len(lines) > n_parties and any(l.strip() for l in lines[n_parties:]):
        return None, f"Пачек {n_parties}, а строк с составом больше."
    result = []
    for i in range(n_parties):
        line = lines[i].strip() if i < len(lines) else ""
        line = re.sub(r"^\s*пачка\s*\d+\s*[:\-–.]?\s*", "", line, flags=re.I)
        if not line:
            result.append({ANY: PARTY_SIZE})
            continue
        slots, err = parse_party(line, names, guild, i + 1)
        if err:
            return None, err
        result.append(slots)
    return result, None


# ---------------- Логика записи ----------------
def remove_user(raid, uid):
    for party in raid["parties"]:
        for lst in party["m"].values():
            lst[:] = [e for e in lst if e["u"] != uid]
    raid["subs"]["list"] = [e for e in raid["subs"]["list"] if e["u"] != uid]


def try_join(raid, uid, role, target="auto"):
    """target: 'auto' (любая пачка), 'sub' (замена) или номер пачки с нуля ('0', '1'...).
    Возвращает None при успехе или текст ошибки."""
    backup = copy.deepcopy((raid["parties"], raid["subs"]))
    remove_user(raid, uid)
    entry = {"u": uid, "r": role}
    if target == "sub":
        if len(raid["subs"]["list"]) < raid["subs"]["cap"]:
            raid["subs"]["list"].append(entry)
            return None
        err = "В замене нет свободных мест."
    else:
        idxs = range(len(raid["parties"])) if target == "auto" else [int(target)]
        for key in (role, ANY):  # сначала своё место, потом «Любой»
            for i in idxs:
                party = raid["parties"][i]
                cap = party["slots"].get(key, 0)
                lst = party["m"].setdefault(key, [])
                if len(lst) < cap:
                    lst.append(entry)
                    return None
        if target == "auto":
            err = "Для этой роли свободных мест нет."
        else:
            err = f"В пачке {int(target) + 1} для этой роли свободных мест нет."
    raid["parties"], raid["subs"] = backup
    return err


def slot_label(key):
    return "Любой" if key == ANY else f"<@&{key}>"


def entry_text(e):
    return f"<@{e['u']}> — <@&{e['r']}>"


def build_embed(raid):
    subs = raid["subs"]
    taken = sum(len(l) for p in raid["parties"] for l in p["m"].values())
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
        for key, cap in party["slots"].items():
            entries = party["m"].get(key, [])
            for j in range(cap):
                if j < len(entries):
                    e = entries[j]
                    out.append(entry_text(e) if key == ANY else f"{slot_label(key)}: <@{e['u']}>")
                else:
                    out.append(f"{slot_label(key)}: —")
        embed.add_field(name=f"Пачка {i}", value="\n".join(out), inline=True)
    if subs["cap"] > 0:
        value = "\n".join(entry_text(e) for e in subs["list"]) or "—"
        embed.add_field(name=f"🔄 Замена ({len(subs['list'])}/{subs['cap']})",
                        value=value, inline=False)
    footer = f"Записано {taken}/{raid['size']}"
    if raid["closed"]:
        footer += " • сбор закрыт"
    embed.set_footer(text=footer)
    return embed


# ---------------- Сообщение сбора ----------------
class JoinView(discord.ui.View):
    """Личное окошко: выбор пачки (или замены) и, если нужно, роли."""

    def __init__(self, message, raid, role_ids, guild):
        super().__init__(timeout=120)
        self.message = message
        self.role = role_ids[0] if len(role_ids) == 1 else None
        self.target = "auto"

        options = [discord.SelectOption(label="Любая свободная пачка", value="auto", default=True)]
        for i, party in enumerate(raid["parties"]):
            total = sum(party["slots"].values())
            used = sum(len(l) for l in party["m"].values())
            options.append(discord.SelectOption(
                label=f"Пачка {i + 1}", value=str(i), description=f"свободно мест: {total - used}"))
        subs = raid["subs"]
        if subs["cap"] > 0:
            options.append(discord.SelectOption(
                label="Замена", value="sub",
                description=f"свободно мест: {subs['cap'] - len(subs['list'])}"))
        party_select = discord.ui.Select(placeholder="Пачка", options=options[:25])
        party_select.callback = self.on_party
        self.add_item(party_select)

        if len(role_ids) > 1:
            role_options = []
            for rid in role_ids[:25]:
                role = guild.get_role(int(rid))
                role_options.append(discord.SelectOption(label=role.name if role else rid, value=rid))
            role_select = discord.ui.Select(placeholder="Твоя роль", options=role_options)
            role_select.callback = self.on_role
            self.add_item(role_select)

        confirm = discord.ui.Button(label="Записаться", style=discord.ButtonStyle.success, emoji="✅")
        confirm.callback = self.on_confirm
        self.add_item(confirm)

    async def on_party(self, interaction: discord.Interaction):
        self.target = interaction.data["values"][0]
        await interaction.response.defer()

    async def on_role(self, interaction: discord.Interaction):
        self.role = interaction.data["values"][0]
        await interaction.response.defer()

    async def on_confirm(self, interaction: discord.Interaction):
        if not self.role:
            return await interaction.response.send_message("Сначала выбери роль.", ephemeral=True)
        async with lock:
            raid = data["raids"].get(str(self.message.id))
            if not raid or raid["closed"]:
                return await interaction.response.edit_message(content="Сбор закрыт.", view=None)
            err = try_join(raid, interaction.user.id, self.role, self.target)
            if err:
                return await interaction.response.send_message(err, ephemeral=True)
            save()
            await self.message.edit(embed=build_embed(raid))
        await interaction.response.edit_message(content="Ты записан ✅", view=None)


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
            # одна пачка, одна роль, замены нет: записываем сразу
            if len(roles) == 1 and len(raid["parties"]) == 1 and raid["subs"]["cap"] == 0:
                err = try_join(raid, interaction.user.id, roles[0])
                if err:
                    return await interaction.response.send_message(err, ephemeral=True)
                save()
                return await interaction.response.edit_message(embed=build_embed(raid))
            await interaction.response.send_message(
                "Выбери пачку" + (" и роль" if len(roles) > 1 else "") + ":",
                view=JoinView(interaction.message, raid, roles, interaction.guild),
                ephemeral=True)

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
class RetryView(discord.ui.View):
    """Кнопка «Исправить и повторить»: открывает окошко с уже введёнными значениями."""

    def __init__(self, boss_name, boss, prefill):
        super().__init__(timeout=300)
        self.boss_name = boss_name
        self.boss = boss
        self.prefill = prefill

    @discord.ui.button(label="Исправить и повторить", style=discord.ButtonStyle.primary, emoji="✏️")
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RaidModal(self.boss_name, self.boss, self.prefill))


class RaidModal(discord.ui.Modal):
    def __init__(self, boss_name, boss, prefill=None):
        super().__init__(title=f"Сбор: {boss_name}"[:45])
        self.boss_name = boss_name
        self.boss = boss
        self.n_parties = max(1, boss["size"] // PARTY_SIZE)
        prefill = prefill or {}

        self.when = discord.ui.TextInput(
            label="Время (20:00 или 07.12 20:00)", placeholder="20:00",
            default=prefill.get("when"), max_length=20)
        default_comp = "\n".join([boss.get("comp") or f"Любой {PARTY_SIZE}"] * self.n_parties)
        self.comp = discord.ui.TextInput(
            label="Роли по пачкам (строка = пачка)",
            style=discord.TextStyle.paragraph,
            default=prefill.get("comp") or default_comp,
            placeholder="Пачка 1: Клерик 1, Стрелок
