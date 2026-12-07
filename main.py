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
VERSION = 3                     # версия формата данных (для разовых обновлений)
TZ = ZoneInfo("Europe/Moscow")  # в каком поясе регистратор вводит время
PARTY_SIZE = 5
MAX_PARTIES = 20                # максимум пачек в одном сборе (20 пачек = 100 человек)
DEFAULT_SUBS = 5                # мест в замене по умолчанию
MAX_SUBS = 10                   # максимум мест в замене
MAX_TYPES = 5                   # максимум категорий в панели (ограничение Discord)
MAX_PER_TYPE = 25               # максимум боссов в одной категории (ограничение Discord)
REGISTRAR_ROLE = "Регистратор"  # кто может создавать сборы и менять список боссов
PING_ROLE = "Состав"            # роль, которую бот пингует при сборе
ANY = "any"                     # служебный ключ для слота «Любой»
LOW_ROLE_SHARE = 0.5            # роль считается «малочисленной», если людей меньше этой доли от среднего
BALANCE_PAGE = 30               # сколько человек показывать на одной странице списка роли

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
    "ver": VERSION,
    "bosses": copy.deepcopy(DEFAULT_BOSSES),
    "roles": [],    # id боевых Discord-ролей (классы / роли в пачке)
    "panels": [],   # где висят панели выбора боссов
    "raids": {},    # активные сборы (ключ: id сообщения)
    "away": {},     # игроки в отпуске: id -> {"until": метка времени или None, "reason": текст}
}


def migrate_raids():
    """Приводит старые сборы к новому формату (состав у каждой пачки свой)."""
    for raid in data["raids"].values():
        if "slots" in raid:
            slots = raid.pop("slots")
            raid["parties"] = [{"slots": dict(slots), "m": p} for p in raid["parties"]]
        raid.setdefault("subs", {"cap": 0, "list": []})


def migrate_bosses(old_ver):
    """Разовая чистка списка (срабатывает один раз при переходе на версию 2)."""
    if old_ver >= 2:
        return
    bosses = data["bosses"]
    for name in list(bosses):
        b = bosses[name]
        if b["type"] in ("Экспедиция", "Трансцендентность"):
            del bosses[name]
        elif b["type"] == "Святилище":
            b["type"] = "Священные земли"
    for name, b in DEFAULT_BOSSES.items():
        bosses.setdefault(name, copy.deepcopy(b))


def load():
    """Загружает данные и возвращает версию, с которой они были сохранены."""
    old_ver = VERSION
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        old_ver = loaded.get("ver", 1)
        data.update(loaded)
    data.setdefault("away", {})
    migrate_raids()
    migrate_bosses(old_ver)
    data["ver"] = VERSION
    if old_ver < VERSION:
        save()
    return old_ver


def save():
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def is_registrar(member):
    return member.guild_permissions.administrator or any(
        r.name == REGISTRAR_ROLE for r in member.roles)


def class_role_ids(member):
    ids = set(data["roles"])
    return [str(r.id) for r in member.roles if str(r.id) in ids]


# ---------------- Отпуск ----------------
def away_info(uid):
    """Возвращает запись об отпуске или None. Закончившийся отпуск удаляется."""
    rec = data["away"].get(str(uid))
    if not rec:
        return None
    if rec["until"] is not None and rec["until"] < datetime.now(TZ).timestamp():
        del data["away"][str(uid)]
        save()
        return None
    return rec


def away_text(rec):
    if rec["until"] is None:
        return "пока не вернётся"
    return f"до <t:{int(rec['until'])}:D>"


def is_in_raid(raid, uid):
    for party in raid["parties"]:
        for lst in party["m"].values():
            if any(e["u"] == uid for e in lst):
                return True
    return any(e["u"] == uid for e in raid["subs"]["list"])


def parse_end_of_day(text):
    """«15.12» или «15.12.2026» -> конец этого дня (23:59). Возвращает datetime или None."""
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?", text.strip())
    if not m:
        return None
    now = datetime.now(TZ)
    try:
        year = int(m[3]) if m[3] else now.year
        dt = datetime(year, int(m[2]), int(m[1]), 23, 59, tzinfo=TZ)
        if not m[3] and dt < now:
            dt = dt.replace(year=year + 1)
    except ValueError:
        return None
    return dt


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


def slots_to_text(slots, guild):
    """Состав пачки в виде строки для окошка редактирования."""
    parts = []
    for key, cap in slots.items():
        if key == ANY:
            name = "Любой"
        else:
            role = guild.get_role(int(key))
            name = role.name if role else "Любой"
        parts.append(f"{name} {cap}")
    return ", ".join(parts)


# ---------------- Логика записи ----------------
def remove_user(raid, uid):
    for party in raid["parties"]:
        for lst in party["m"].values():
            lst[:] = [e for e in lst if e["u"] != uid]
    raid["subs"]["list"] = [e for e in raid["subs"]["list"] if e["u"] != uid]


def place_entry(parties, e):
    """Ставит человека в первую подходящую пачку (сначала своя роль, потом «Любой»)."""
    for key in (e["r"], ANY):
        for p in parties:
            cap = p["slots"].get(key, 0)
            lst = p["m"].setdefault(key, [])
            if len(lst) < cap:
                lst.append(e)
                return True
    return False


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
        parties = raid["parties"] if target == "auto" else [raid["parties"][int(target)]]
        if place_entry(parties, entry):
            return None
        if target == "auto":
            err = "Для этой роли свободных мест нет."
        else:
            err = f"В пачке {int(target) + 1} для этой роли свободных мест нет."
    raid["parties"], raid["subs"] = backup
    return err


def rebuild(raid, party_slots, subs_cap):
    """Пересобирает пачки и замену под новое число мест, не теряя записавшихся.
    Возвращает (parties, subs, ошибка)."""
    parties = [{"slots": s, "m": {k: [] for k in s}} for s in party_slots]
    subs = {"cap": subs_cap, "list": []}
    overflow = []
    # 1) все остаются на своих местах, если место ещё есть
    for i, old in enumerate(raid["parties"]):
        for key, lst in old["m"].items():
            for e in lst:
                if (i < len(parties)
                        and len(parties[i]["m"].get(key, [])) < parties[i]["slots"].get(key, 0)):
                    parties[i]["m"][key].append(e)
                else:
                    overflow.append(e)
    for e in raid["subs"]["list"]:
        if len(subs["list"]) < subs_cap:
            subs["list"].append(e)
        else:
            overflow.append(e)
    # 2) кому не хватило места: в другую пачку, затем в замену
    lost = []
    for e in overflow:
        if place_entry(parties, e):
            continue
        if len(subs["list"]) < subs_cap:
            subs["list"].append(e)
        else:
            lost.append(e)
    if lost:
        who = ", ".join(f"<@{e['u']}>" for e in lost)
        return None, None, f"Не помещаются: {who}. Оставь больше мест или увеличь замену."
    return parties, subs, None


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


class RetryView(discord.ui.View):
    """Кнопка «Исправить и повторить»: открывает окошко заново с уже введёнными значениями."""

    def __init__(self, make_modal):
        super().__init__(timeout=300)
        self.make_modal = make_modal

    @discord.ui.button(label="Исправить и повторить", style=discord.ButtonStyle.primary, emoji="✏️")
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(self.make_modal())


class EditModal(discord.ui.Modal):
    """Изменение мест в уже созданном сборе."""

    def __init__(self, message, raid, prefill=None):
        super().__init__(title=f"Места: {raid['boss']}"[:45])
        self.message = message
        self.raid = raid
        prefill = prefill or {}
        default_comp = "\n".join(slots_to_text(p["slots"], message.guild) for p in raid["parties"])
        self.comp = discord.ui.TextInput(
            label="Роли по пачкам (строка = пачка)",
            style=discord.TextStyle.paragraph,
            default=prefill.get("comp") or default_comp,
            placeholder="Добавь строку, чтобы добавить пачку; убери, чтобы убрать",
            max_length=4000)
        self.subs = discord.ui.TextInput(
            label=f"Мест в замену (0–{MAX_SUBS})",
            default=prefill.get("subs") or str(raid["subs"]["cap"]), max_length=2)
        self.add_item(self.comp)
        self.add_item(self.subs)

    async def fail(self, interaction: discord.Interaction, text: str):
        prefill = {"comp": self.comp.value, "subs": self.subs.value}
        await interaction.response.send_message(
            text, view=RetryView(lambda: EditModal(self.message, self.raid, prefill)), ephemeral=True)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            subs_cap = int(self.subs.value.strip() or 0)
        except ValueError:
            return await self.fail(interaction, "Замена должна быть числом.")
        if not 0 <= subs_cap <= MAX_SUBS:
            return await self.fail(interaction, f"Замена: от 0 до {MAX_SUBS}.")

        lines = self.comp.value.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        n_parties = max(1, len(lines))
        if n_parties > MAX_PARTIES:
            return await self.fail(interaction, f"Пачек может быть не больше {MAX_PARTIES}.")
        party_slots, err = parse_all("\n".join(lines), interaction.guild, n_parties)
        if err:
            return await self.fail(interaction, err)

        async with lock:
            raid = data["raids"].get(str(self.message.id))
            if not raid or raid["closed"]:
                return await interaction.response.send_message("Сбор закрыт.", ephemeral=True)
            parties, subs, err = rebuild(raid, party_slots, subs_cap)
            if err:
                return await self.fail(interaction, err)
            raid["parties"], raid["subs"] = parties, subs
            raid["size"] = n_parties * PARTY_SIZE
            save()
            await self.message.edit(embed=build_embed(raid))
        await interaction.response.send_message("Места обновлены ✅", ephemeral=True)


class RaidView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Записаться", style=discord.ButtonStyle.success, emoji="✅", custom_id="raid:join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with lock:
            raid = data["raids"].get(str(interaction.message.id))
            if not raid or raid["closed"]:
                return await interaction.response.send_message("Сбор закрыт.", ephemeral=True)
            rec = away_info(interaction.user.id)
            if rec and (rec["until"] is None or raid["ts"] <= rec["until"]):
                return await interaction.response.send_message(
                    f"Ты в отпуске ({away_text(rec)}). Чтобы вернуться раньше, напиши /back.",
                    ephemeral=True)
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

    @discord.ui.button(label="Изменить места", style=discord.ButtonStyle.secondary, emoji="✏️", custom_id="raid:edit")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        raid = data["raids"].get(str(interaction.message.id))
        if not raid or raid["closed"]:
            return await interaction.response.send_message("Сбор закрыт.", ephemeral=True)
        if interaction.user.id != raid["author"] and not is_registrar(interaction.user):
            return await interaction.response.send_message(
                "Менять места может только организатор или регистратор.", ephemeral=True)
        await interaction.response.send_modal(EditModal(interaction.message, raid))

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
            placeholder="Пачка 1: Клерик 1, Стрелок 1, Любой 3\nПачка 2: Любой 5",
            max_length=4000)
        self.subs = discord.ui.TextInput(
            label=f"Мест в замену (0–{MAX_SUBS})",
            default=prefill.get("subs") or str(DEFAULT_SUBS), max_length=2)
        self.comment = discord.ui.TextInput(
            label="Комментарий (необязательно)", required=False,
            default=prefill.get("comment") or None, max_length=200)
        for item in (self.when, self.comp, self.subs, self.comment):
            self.add_item(item)

    async def fail(self, interaction: discord.Interaction, text: str):
        prefill = {
            "when": self.when.value,
            "comp": self.comp.value,
            "subs": self.subs.value,
            "comment": self.comment.value,
        }
        await interaction.response.send_message(
            text, view=RetryView(lambda: RaidModal(self.boss_name, self.boss, prefill)), ephemeral=True)

    async def on_submit(self, interaction: discord.Interaction):
        dt = parse_time(self.when.value)
        if not dt:
            return await self.fail(
                interaction, "Не понял время. Примеры: `20:00`, `20 00`, `07.12 20:00`.")
        try:
            subs_cap = int(self.subs.value.strip() or 0)
        except ValueError:
            return await self.fail(interaction, "Замена должна быть числом.")
        if not 0 <= subs_cap <= MAX_SUBS:
            return await self.fail(interaction, f"Замена: от 0 до {MAX_SUBS}.")
        party_slots, err = parse_all(self.comp.value, interaction.guild, self.n_parties)
        if err:
            return await self.fail(interaction, err)

        raid = {
            "boss": self.boss_name,
            "size": self.boss["size"],
            "author": interaction.user.id,
            "channel": interaction.channel_id,  # нужен для напоминаний
            "ts": int(dt.timestamp()),
            "comment": self.comment.value.strip(),
            "closed": False,
            "reminded": [],
            "parties": [{"slots": s, "m": {k: [] for k in s}} for s in party_slots],
            "subs": {"cap": subs_cap, "list": []},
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


# ---------------- Панель выбора боссов ----------------
class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        groups = {}
        for name, b in data["bosses"].items():
            groups.setdefault(b["type"], []).append(name)
        for typ, names in list(groups.items())[:MAX_TYPES]:
            select = discord.ui.Select(
                placeholder=f"{typ}…",
                custom_id=f"pick:{typ}"[:100],
                options=[
                    discord.SelectOption(
                        label=n[:100], value=n,
                        description=f"{data['bosses'][n]['size']} чел.")
                    for n in names[:MAX_PER_TYPE]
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
        try:  # сразу сбрасываем выбранный пункт, чтобы можно было выбрать тот же данж снова
            await interaction.message.edit(view=PanelView())
        except Exception:
            pass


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


async def refresh_raid_views():
    """Один раз обновляет кнопки у открытых сборов (добавляет «Изменить места»)."""
    await bot.wait_until_ready()
    for raid_id, raid in list(data["raids"].items()):
        if raid["closed"] or not raid.get("channel"):
            continue
        try:
            channel = bot.get_channel(raid["channel"]) or await bot.fetch_channel(raid["channel"])
            await channel.get_partial_message(int(raid_id)).edit(view=RaidView())
        except discord.HTTPException:
            pass
        await asyncio.sleep(1)


# ---------------- Напоминания ----------------
def participants(raid):
    """Возвращает (основной состав, замена): списки id без повторов."""
    main, seen = [], set()
    for party in raid["parties"]:
        for lst in party["m"].values():
            for e in lst:
                if e["u"] not in seen:
                    seen.add(e["u"])
                    main.append(e["u"])
    subs = []
    for e in raid["subs"]["list"]:
        if e["u"] not in seen:
            seen.add(e["u"])
            subs.append(e["u"])
    return main, subs


def chunk_mentions(ids, limit=1500):
    """Режет список тегов на куски, чтобы влезть в лимит Discord на длину сообщения."""
    chunks, cur = [], ""
    for uid in ids:
        mention = f"<@{uid}> "
        if len(cur) + len(mention) > limit:
            chunks.append(cur.strip())
            cur = ""
        cur += mention
    if cur:
        chunks.append(cur.strip())
    return chunks


async def send_reminder(raid_id, raid, offset):
    main, subs = participants(raid)
    if not main and not subs:
        return
    channel = bot.get_channel(raid["channel"]) or await bot.fetch_channel(raid["channel"])
    if offset == 0:
        head = f"🔔 Сбор на **{raid['boss']}** начинается сейчас!"
    else:
        head = (f"⏰ Через {offset} мин. сбор на **{raid['boss']}** "
                f"(<t:{raid['ts']}:t>, <t:{raid['ts']}:R>)")
    parts = []
    main_chunks = chunk_mentions(main)
    if main_chunks:
        parts.append(f"{head}\nУчастники: {main_chunks[0]}")
        parts.extend(main_chunks[1:])
    else:
        parts.append(head)
    parts.extend(f"Замена: {c}" for c in chunk_mentions(subs))

    allowed = discord.AllowedMentions(users=True, roles=False, everyone=False)
    first = True
    for text in parts:
        if first:
            first = False
            try:  # первое сообщение отправляем ответом на сообщение сбора
                await channel.get_partial_message(int(raid_id)).reply(
                    text, allowed_mentions=allowed, mention_author=False)
                continue
            except discord.HTTPException:
                pass
        await channel.send(text, allowed_mentions=allowed)


@tasks.loop(seconds=30)
async def reminder_loop():
    now = datetime.now(TZ).timestamp()
    due = []
    changed = False
    async with lock:
        for raid_id, raid in data["raids"].items():
            if raid["closed"] or not raid.get("channel"):
                continue
            sent = raid.setdefault("reminded", [])
            for offset in REMINDER_OFFSETS:
                if offset in sent:
                    continue
                moment = raid["ts"] - offset * 60
                if now < moment:
                    continue
                sent.append(offset)
                changed = True
                if now - moment <= REMINDER_GRACE:  # окно пропущено: не шлём запоздавшее
                    due.append((raid_id, copy.deepcopy(raid), offset))
        if changed:
            save()
    for raid_id, raid, offset in due:
        try:
            await send_reminder(raid_id, raid, offset)
        except Exception as e:
            print("Не удалось отправить напоминание:", e)


@reminder_loop.before_loop
async def before_reminder_loop():
    await bot.wait_until_ready()


# ---------------- Бот и команды ----------------
class Bot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True  # нужен для /balance (список участников по ролям)
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        old_ver = load()
        panel_view = PanelView()
        if panel_view.children:
            self.add_view(panel_view)
        self.add_view(RaidView())
        try:
            synced = await self.tree.sync()
            print(f"Синхронизировано команд: {len(synced)}: " + ", ".join(c.name for c in synced))
        except Exception as e:
            print("ОШИБКА синхронизации команд:", e)
        reminder_loop.start()
        if old_ver < 2:  # список боссов изменился: обновить панели в каналах
            try:
                await refresh_panels()
            except Exception as e:
                print("Не удалось обновить панель:", e)
        if old_ver < 3:  # добавить кнопку «Изменить места» в открытые сборы
            asyncio.create_task(refresh_raid_views())


bot = Bot()


def all_types():
    return sorted({b["type"] for b in data["bosses"].values()})


async def boss_autocomplete(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=n, value=n)
            for n in data["bosses"] if current.lower() in n.lower()][:25]


async def type_autocomplete(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=t, value=t)
            for t in all_types() if current.lower() in t.lower()][:25]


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


@bot.tree.command(name="boss_add", description="Добавить босса / данж или изменить существующего")
@app_commands.guild_only()
@app_commands.rename(name="название", size="человек", typ="тип", comp="состав")
@app_commands.describe(
    name="Название босса или данжа (если такое уже есть, оно обновится)",
    size="Сколько человек нужно (кратно 5, максимум 100)",
    typ="Категория в списке: выбери существующую или напиши новую",
    comp="Состав одной пачки по умолчанию, например: Целитель 1, Любой 4 (необязательно)")
@app_commands.autocomplete(typ=type_autocomplete)
async def boss_add(interaction: discord.Interaction, name: str, size: int, typ: str, comp: str = ""):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    if size <= 0 or size % PARTY_SIZE or size > MAX_PARTIES * PARTY_SIZE:
        return await interaction.response.send_message(
            f"Число человек должно быть кратно {PARTY_SIZE}, не больше {MAX_PARTIES * PARTY_SIZE}.",
            ephemeral=True)
    if len(name) > 90 or len(typ) > 40:
        return await interaction.response.send_message("Слишком длинное название или категория.", ephemeral=True)
    types = all_types()
    if typ not in types and len(types) >= MAX_TYPES:
        return await interaction.response.send_message(
            f"В панели может быть не больше {MAX_TYPES} категорий. Используй существующую: {', '.join(types)}.",
            ephemeral=True)
    in_type = [n for n, b in data["bosses"].items() if b["type"] == typ and n != name]
    if len(in_type) >= MAX_PER_TYPE:
        return await interaction.response.send_message(
            f"В категории «{typ}» уже {MAX_PER_TYPE} боссов, это максимум для списка.", ephemeral=True)
    async with lock:
        data["bosses"][name] = {"size": size, "type": typ, "comp": comp}
        save()
    await refresh_panels()
    await interaction.response.send_message(f"✅ «{name}» ({size} чел., {typ}) сохранён.", ephemeral=True)


@bot.tree.command(name="boss_rename", description="Переименовать босса / данж")
@app_commands.guild_only()
@app_commands.rename(old="старое", new="новое")
@app_commands.describe(old="Текущее название", new="Новое название")
@app_commands.autocomplete(old=boss_autocomplete)
async def boss_rename(interaction: discord.Interaction, old: str, new: str):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    new = new.strip()
    if old not in data["bosses"]:
        return await interaction.response.send_message("Такого нет в списке.", ephemeral=True)
    if not new or len(new) > 90:
        return await interaction.response.send_message("Название пустое или слишком длинное.", ephemeral=True)
    if new in data["bosses"] and new != old:
        return await interaction.response.send_message("Босс с таким названием уже есть.", ephemeral=True)
    async with lock:
        # порядок в списке сохраняется
        data["bosses"] = {(new if n == old else n): b for n, b in data["bosses"].items()}
        save()
    await refresh_panels()
    await interaction.response.send_message(f"✏️ «{old}» теперь «{new}».", ephemeral=True)


@bot.tree.command(name="type_rename", description="Переименовать категорию в списке")
@app_commands.guild_only()
@app_commands.rename(old="старая", new="новая")
@app_commands.describe(old="Текущая категория", new="Новое название категории")
@app_commands.autocomplete(old=type_autocomplete)
async def type_rename(interaction: discord.Interaction, old: str, new: str):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    new = new.strip()
    if old not in all_types():
        return await interaction.response.send_message("Такой категории нет.", ephemeral=True)
    if not new or len(new) > 40:
        return await interaction.response.send_message("Название пустое или слишком длинное.", ephemeral=True)
    count = sum(1 for b in data["bosses"].values() if b["type"] in (old, new))
    if new != old and count > MAX_PER_TYPE:
        return await interaction.response.send_message(
            f"После объединения в категории было бы больше {MAX_PER_TYPE} боссов.", ephemeral=True)
    async with lock:
        for b in data["bosses"].values():
            if b["type"] == old:
                b["type"] = new
        save()
    await refresh_panels()
    await interaction.response.send_message(f"✏️ Категория «{old}» теперь «{new}».", ephemeral=True)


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


# ---------------- Отпуск ----------------
@bot.tree.command(name="away", description="Уйти в отпуск: бот уберёт тебя из будущих сборов")
@app_commands.guild_only()
@app_commands.rename(until="до", reason="причина")
@app_commands.describe(
    until="До какой даты, например 15.12 или 15.12.2026 (пусто = пока сам не вернёшься)",
    reason="Причина (необязательно)")
async def away(interaction: discord.Interaction, until: str = "", reason: str = ""):
    until_ts = None
    if until.strip():
        dt = parse_end_of_day(until)
        if not dt:
            return await interaction.response.send_message(
                "Не понял дату. Примеры: `15.12` или `15.12.2026`.", ephemeral=True)
        if dt < datetime.now(TZ):
            return await interaction.response.send_message("Эта дата уже прошла.", ephemeral=True)
        until_ts = int(dt.timestamp())

    await interaction.response.defer(ephemeral=True)
    uid = interaction.user.id
    now = datetime.now(TZ).timestamp()
    changed = []
    async with lock:
        data["away"][str(uid)] = {"until": until_ts, "reason": reason.strip()[:100]}
        for raid_id, raid in data["raids"].items():
            if raid["closed"] or not raid.get("channel") or raid["ts"] < now:
                continue
            if until_ts is not None and raid["ts"] > until_ts:
                continue
            if is_in_raid(raid, uid):
                remove_user(raid, uid)
                changed.append((raid_id, raid["channel"], build_embed(raid)))
        save()

    for raid_id, channel_id, embed in changed:  # обновляем сообщения сборов
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            await channel.get_partial_message(int(raid_id)).edit(embed=embed)
        except discord.HTTPException:
            pass

    rec = data["away"][str(uid)]
    text = f"🏖 Ты в отпуске {away_text(rec)}."
    if changed:
        text += f" Убрал тебя из сборов: {len(changed)}."
    text += " Чтобы вернуться раньше, напиши /back."
    await interaction.followup.send(text, ephemeral=True)


@bot.tree.command(name="back", description="Вернуться из отпуска")
@app_commands.guild_only()
async def back(interaction: discord.Interaction):
    async with lock:
        had = data["away"].pop(str(interaction.user.id), None)
        save()
    if had:
        await interaction.response.send_message("С возвращением! Можно записываться на сборы.", ephemeral=True)
    else:
        await interaction.response.send_message("Ты и так не в отпуске.", ephemeral=True)


@bot.tree.command(name="away_list", description="Кто сейчас в отпуске")
@app_commands.guild_only()
async def away_list(interaction: discord.Interaction):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    lines = []
    for uid in list(data["away"]):
        rec = away_info(int(uid))
        if not rec:
            continue
        line = f"• <@{uid}> — {away_text(rec)}"
        if rec.get("reason"):
            line += f" ({rec['reason']})"
        lines.append(line)
    text = "🏖 **В отпуске:**\n" + "\n".join(lines) if lines else "Сейчас никто не в отпуске."
    await interaction.response.send_message(
        text[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# ---------------- Баланс ролей ----------------
def role_rows(guild):
    """Боевые роли с их участниками, от самой многочисленной к самой малой."""
    rows = []
    for rid in data["roles"]:
        role = guild.get_role(int(rid))
        if role:
            rows.append((role, [m for m in role.members if not m.bot]))
    rows.sort(key=lambda r: len(r[1]), reverse=True)
    return rows[:25]  # у Discord не больше 25 пунктов в списке и 25 блоков в карточке


def balance_overview(guild, rows):
    all_ids, away_ids = set(), set()
    for _, members in rows:
        for m in members:
            all_ids.add(m.id)
            if away_info(m.id):
                away_ids.add(m.id)
    total = len(all_ids)
    no_role = sum(1 for m in guild.members if not m.bot and m.id not in all_ids)
    top = max(len(m) for _, m in rows) or 1
    avg = sum(len(m) for _, m in rows) / len(rows)

    embed = discord.Embed(
        title="⚖️ Баланс ролей",
        description=(f"👥 Игроков с боевой ролью: **{total}**\n"
                     f"🏖 В отпуске: **{len(away_ids)}**\n"
                     f"❔ Без боевой роли: **{no_role}**"),
        color=discord.Color.blurple())
    for role, members in rows:
        n = len(members)
        filled = round(10 * n / top)
        bar = "▰" * filled + "▱" * (10 - filled)
        pct = round(100 * n / total) if total else 0
        away_n = sum(1 for m in members if m.id in away_ids)
        value = f"`{bar}`\n**{n}** чел. · {pct}%"
        if away_n:
            value += f"\n🏖 в отпуске: {away_n}"
        if n < avg * LOW_ROLE_SHARE:
            value += "\n⚠️ мало"
        embed.add_field(name=role.name, value=value, inline=True)
    embed.set_footer(text="Игрок с несколькими ролями считается в каждой • "
                          "Выбери роль ниже, чтобы увидеть список")
    return embed


def balance_detail(role, members, page):
    away_ids = {m.id for m in members if away_info(m.id)}
    members = sorted(members, key=lambda m: (m.id in away_ids, m.display_name.lower()))
    pages = max(1, (len(members) + BALANCE_PAGE - 1) // BALANCE_PAGE)
    page = min(max(page, 0), pages - 1)
    chunk = members[page * BALANCE_PAGE:(page + 1) * BALANCE_PAGE]
    lines = [f"`{page * BALANCE_PAGE + i + 1:>2}.` {m.mention}" + (" 🏖" if m.id in away_ids else "")
             for i, m in enumerate(chunk)]
    desc = f"👥 **{len(members)}** участников"
    if away_ids:
        desc += f" · 🏖 в отпуске: **{len(away_ids)}**"
    desc += "\n\n" + ("\n".join(lines) or "Пока никого.")
    embed = discord.Embed(
        title=f"👥 {role.name}", description=desc,
        color=role.color if role.color.value else discord.Color.blurple())
    embed.set_footer(text=f"Страница {page + 1}/{pages}")
    return embed, page, pages


class BalanceView(discord.ui.View):
    """Сводка по ролям и список участников выбранной роли."""

    def __init__(self, guild, selected=None, page=0):
        super().__init__(timeout=300)
        self.guild = guild
        self.selected = selected
        rows = role_rows(guild)
        chosen = next(((r, m) for r, m in rows if str(r.id) == selected), None)

        options = [
            discord.SelectOption(
                label=role.name[:100], value=str(role.id), description=f"{len(members)} чел.",
                default=(str(role.id) == selected))
            for role, members in rows
        ]
        select = discord.ui.Select(placeholder="Выбери роль, чтобы увидеть список", options=options)
        select.callback = self.on_select
        self.add_item(select)

        if chosen:
            self.embed, self.page, pages = balance_detail(chosen[0], chosen[1], page)
            prev_btn = discord.ui.Button(label="◀", disabled=self.page == 0)
            next_btn = discord.ui.Button(label="▶", disabled=self.page >= pages - 1)
            summary_btn = discord.ui.Button(label="📊 Сводка", style=discord.ButtonStyle.primary)
            prev_btn.callback = self.on_prev
            next_btn.callback = self.on_next
            summary_btn.callback = self.on_summary
            for b in (prev_btn, next_btn, summary_btn):
                self.add_item(b)
        else:
            self.selected = None
            self.page = 0
            self.embed = balance_overview(guild, rows)

    async def show(self, interaction: discord.Interaction, view):
        await interaction.response.edit_message(embed=view.embed, view=view)

    async def on_select(self, interaction: discord.Interaction):
        await self.show(interaction, BalanceView(self.guild, interaction.data["values"][0], 0))

    async def on_prev(self, interaction: discord.Interaction):
        await self.show(interaction, BalanceView(self.guild, self.selected, self.page - 1))

    async def on_next(self, interaction: discord.Interaction):
        await self.show(interaction, BalanceView(self.guild, self.selected, self.page + 1))

    async def on_summary(self, interaction: discord.Interaction):
        await self.show(interaction, BalanceView(self.guild))


@bot.tree.command(name="balance", description="Сколько человек в каждой боевой роли и кто в них")
@app_commands.guild_only()
async def balance(interaction: discord.Interaction):
    if not is_registrar(interaction.user):
        return await interaction.response.send_message("Нет прав.", ephemeral=True)
    if not role_rows(interaction.guild):
        return await interaction.response.send_message(
            "Боевые роли не заданы. Добавь их командой /role_add.", ephemeral=True)
    view = BalanceView(interaction.guild)
    await interaction.response.send_message(
        embed=view.embed, view=view, ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_ready():
    print(f"Бот запущен как {bot.user}")


try:
    bot.run(TOKEN)
except discord.PrivilegedIntentsRequired:
    print("ОШИБКА: включи Server Members Intent: Discord Developer Portal -> твоё приложение -> "
          "Bot -> Privileged Gateway Intents -> Server Members Intent, затем сохрани и перезапусти бота.")
