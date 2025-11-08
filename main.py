from typing import Final
from dotenv import load_dotenv
from telegram import Update
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters
import aiohttp
import asyncio
import requests
import os
import fitz
from PIL import Image
import io
from tqdm.asyncio import tqdm_asyncio

load_dotenv()

TOKEN: Final = os.getenv("MANGA_BOT_TOKEN")
BASE_URL = "https://api.mangadex.org"
CHAPTERS_PER_PAGE = 10

# Runtime caches
chapter_cache_by_id = {}
chapter_cache_by_chat_manga = {}
messages_to_cleanup = {}


def fmt_chapter_label(ch): # formats the chapters when showing them to user : Vol.Ch - Ch_Title
    attrs = ch["attributes"]
    num = attrs.get("chapter", "?")
    vol = attrs.get("volume", "")
    title = attrs.get("title", "")
    parts = []
    if vol: parts.append(f"Vol {vol}")
    if num: parts.append(f"Ch {num}")
    label = " • ".join(parts) if parts else "Unknown"
    if title: label += f" — {title}"
    return label

def add_cleanup_msg(chat_id: int, msg_id: int): # adds messages to delete after
    messages_to_cleanup.setdefault(chat_id, []).append(msg_id)

async def cleanup_messages(context: ContextTypes.DEFAULT_TYPE, chat_id: int): # cleans up the messages
    for mid in messages_to_cleanup.get(chat_id, []):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=mid)
        except:
            pass
    messages_to_cleanup.pop(chat_id, None) # just deletes the messages


def search_manga(title): # gets manga from the API
    r = requests.get(f"{BASE_URL}/manga", params={"title": title})
    return r.json().get("data", [])

def get_chapters(manga_id): # gets chapter data from the api
    r = requests.get(
        f"{BASE_URL}/manga/{manga_id}/feed",
        params={"translatedLanguage[]": ["en"], "order[chapter]": "asc"}
    )
    chapters = r.json().get("data", [])
    for ch in chapters:
        chapter_cache_by_id[ch["id"]] = ch
    return chapters

def get_chapter_images(chapter_id): # gets all the image data from the api, 2 types: data-saver / data
    r = requests.get(f"{BASE_URL}/at-home/server/{chapter_id}")
    return r.json()


def compress_resize_image(img_bytes, max_width=1000, quality=75): # resizes the jpgs to compress the images
    """Resize and compress image before adding to PDF."""
    img = Image.open(io.BytesIO(img_bytes))
    w, h = img.size
    if w > max_width:
        new_h = int(h * (max_width / w))
        img = img.resize((max_width, new_h), Image.LANCZOS)
    out = io.BytesIO()
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    img.save(out, format="JPEG", quality=quality, optimize=True)
    return out.getvalue()


async def download_chapter_images(base_url, hash_val, files): # downloads all the chapter images
    async def download(session, url):
        async with session.get(url) as resp:
            resp.raise_for_status()
            return await resp.read()

    async with aiohttp.ClientSession() as session:
        tasks = [download(session, f"{base_url}/data-saver/{hash_val}/{f}") for f in files]
        results = []
        for coro in tqdm_asyncio.as_completed(tasks, desc="Downloading images", total=len(tasks)):
            results.append(await coro)
        return results

# bot commands
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Welcome! Send a manga title to search and select chapters.")

async def help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Send a manga title to search and select chapters.")

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = (update.message.text or "").strip()
    if not query:
        return

    results = search_manga(query)
    if not results:
        await update.message.reply_text("No results found.")
        return

    results = results[:5]
    chat_id = update.effective_chat.id
    keyboard = []
    text_lines = ["Search results:"]
    for idx, manga in enumerate(results):
        title = manga.get("attributes", {}).get("title", {}).get("en") or "Untitled"
        text_lines.append(f"{idx+1}. {title}")
        keyboard.append([InlineKeyboardButton(f"{idx+1}", callback_data=f"manga:{manga['id']}")])

    msg = await update.message.reply_text(
        "\n".join(text_lines) + "\n\nTap a button to select a manga.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    add_cleanup_msg(chat_id, msg.message_id)

async def show_chapter_page(update, context, manga_id, manga_title, page):
    chat_id = update.effective_chat.id
    key = f"{chat_id}:{manga_id}"
    chapters = chapter_cache_by_chat_manga.get(key)
    if not chapters:
        chapters = get_chapters(manga_id)
        chapter_cache_by_chat_manga[key] = chapters

    start = page * CHAPTERS_PER_PAGE
    end = min(start + CHAPTERS_PER_PAGE, len(chapters))
    page_items = chapters[start:end]

    if not page_items:
        await update.message.reply_text("No chapters found.")
        return

    text_lines = [f"{manga_title} — Chapters (page {page+1})"]
    keyboard = []
    for idx, ch in enumerate(page_items):
        global_index = start + idx
        label = fmt_chapter_label(ch)
        text_lines.append(f"{global_index+1}. {label}")
        keyboard.append([InlineKeyboardButton(f"{global_index+1}", callback_data=f"chap:{ch['id']}")])

    keyboard.append([InlineKeyboardButton("❌", callback_data="Cancel")])

    

    nav_row = []
    if start > 0:
        nav_row.append(InlineKeyboardButton("<- Prev", callback_data=f"page:{manga_id}:{page-1}"))
    if end < len(chapters):
        nav_row.append(InlineKeyboardButton("Next ->", callback_data=f"page:{manga_id}:{page+1}"))
    if nav_row:
        keyboard.append(nav_row)


    if update.callback_query:
        await update.callback_query.edit_message_text(
            "\n".join(text_lines),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        msg = await update.message.reply_text(
            "\n".join(text_lines),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        add_cleanup_msg(chat_id, msg.message_id)

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE): # user interacts with the inline messages
    query = update.callback_query
    data = query.data
    chat_id = query.message.chat_id
    await query.answer()

    if data.startswith("manga:"):
        manga_id = data.split(":")[1]
        manga_title = "Manga"
        await show_chapter_page(update, context, manga_id, manga_title, page=0)

    elif data.startswith("page:"):
        _, manga_id, page = data.split(":")
        await show_chapter_page(update, context, manga_id, "Manga", int(page))

    elif data.startswith("chap:"):
        chap_id = data.split(":")[1]
        chapter = chapter_cache_by_id.get(chap_id)
        if not chapter:
            await context.bot.send_message(chat_id=chat_id, text="Chapter not found in cache.")
            return

        label = fmt_chapter_label(chapter)
        msg = await context.bot.send_message(chat_id=chat_id, text=f"⬇ Downloading {label} ...")

        chap_info = get_chapter_images(chap_id)
        base = chap_info["baseUrl"]
        hash_val = chap_info["chapter"]["hash"]
        files = chap_info["chapter"].get("dataSaver", chap_info["chapter"]["data"])

        images = await download_chapter_images(base, hash_val, files)

        # compress + resize images
        compressed_images = [compress_resize_image(img) for img in images]

        # create PDF
        pdf_path = f"{chap_id}.pdf"
        doc = fitz.open()
        for img in compressed_images:
            pix = fitz.Pixmap(img)
            page_rect = fitz.Rect(0, 0, pix.width, pix.height)
            page = doc.new_page(width=pix.width, height=pix.height)
            page.insert_image(page_rect, stream=img)
        doc.save(pdf_path)
        doc.close()

        # send PDF
        with open(pdf_path, "rb") as f:
            await context.bot.send_document(chat_id=chat_id, document=f, filename=f"{label}.pdf")

        os.remove(pdf_path)
        await msg.delete()
        await cleanup_messages(context, chat_id)

#error handler
async def error(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print(f"Update: {update} caused error {context.error}")

def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    print("Manga bot running...")
    app.add_error_handler(error)
    app.run_polling(poll_interval=3)

if __name__ == "__main__":
    main()
