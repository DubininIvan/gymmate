/* ==========================================================================
   VANORMOS / VANORMOUS TELEGRAM BOT — Cloudflare Worker
   --------------------------------------------------------------------------
   ЧТО НАСТРОИТЬ ПЕРЕД ДЕПЛОЕМ (блок НАСТРОЙКИ ниже):
   1) BOT_TOKEN         — токен бота от @BotFather
   2) WEBHOOK_SECRET    — придумайте случайную строку (та же в setWebhook)
   3) ADMIN_CHAT_ID     — ваш Telegram ID (узнать у @userinfobot)
   4) CATALOG_URL       — адрес сайта (уже указан: https://vanormous.onrender.com)
   5) SUPPORT_USERNAME  — рабочий @username поддержки (без @)
   6) STARS / GIFTS     — названия и цены в РУБЛЯХ (когда скажут цены)
   7) PAYMENTS          — ваши номера и банки для приёма рублей
   ========================================================================== */

/* =========
   НАСТРОЙКИ — ЗАПОЛНИ ЭТИ ДАННЫЕ
========= */
const BOT_TOKEN = "ВСТАВЬ_ТОКЕН_БОТА";
const WEBHOOK_SECRET = "Vanormos_secret_2026_abc123";
const ADMIN_CHAT_ID = "ВСТАВЬ_СВОЙ_TELEGRAM_ID";

// Сайт: каталог + приём заказов в админку (/api/bot/order)
const CATALOG_URL = "https://vanormous.onrender.com";

// Рабочий юзернейм поддержки, без @
const SUPPORT_USERNAME = "ВСТАВЬ_РАБОЧИЙ_ЮЗЕРНЕЙМ";

/* =========
   ТОВАРЫ И ЦЕНЫ (В РУБЛЯХ)
   Впиши цены в поле price вместо 0, когда будут известны.
========= */
const STARS = [
  { name: "50 звёзд", price: 76.73 },
  { name: "75 звёзд", price: 120.24 },
  { name: "100 звёзд", price: 160.08 },
  { name: "150 звёзд", price: 239.75 }
];

// Подарки Telegram (то, что обычно покупается за звёзды) — продаём за рубли.
// Цены взяты с каталога: количество звёзд → цена в рублях.
const GIFTS = [
  { emoji: "🎀", name: "Бант", stars: 15, price: 24.82 },
  { emoji: "🧸", name: "Мишка", stars: 15, price: 24.82 },
  { emoji: "🎁", name: "Подарок", stars: 25, price: 40.01 },
  { emoji: "🌹", name: "Роза", stars: 25, price: 40.01 },
  { emoji: "🎂", name: "Торт", stars: 50, price: 76.73 },
  { emoji: "💐", name: "Букет", stars: 50, price: 76.73 },
  { emoji: "🚀", name: "Ракета", stars: 50, price: 76.73 },
  { emoji: "🏆", name: "Кубок", stars: 100, price: 160.08 },
  { emoji: "💍", name: "Кольцо", stars: 100, price: 160.08 },
  { emoji: "💎", name: "Алмаз", stars: 100, price: 160.08 },
  { emoji: "🍾", name: "Шампанское", stars: 150, price: 239.75 },
  { emoji: "🔥", name: "Факел", stars: 329, price: 529.42 }
];

// Наши номера и банки для приёма рублей. Можно добавить сколько угодно строк.
const PAYMENTS = [
  { bank: "Т-Банк", phone: "+7 928 842 4272", recipient: "Максим.М." }
];

/* =========
   TELEGRAM API
========= */
async function tg(method, data) {
  if (!BOT_TOKEN || BOT_TOKEN.includes("ВСТАВЬ")) {
    throw new Error("Не указан токен бота");
  }
  const response = await fetch(
    "https://api.telegram.org/bot" + BOT_TOKEN + "/" + method,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data)
    }
  );
  const result = await response.json();
  if (!result.ok) {
    throw new Error(JSON.stringify(result));
  }
  return result;
}

/* =========
   ОТПРАВКА СООБЩЕНИЙ
========= */
async function send(chatId, text, keyboard) {
  const data = { chat_id: chatId, text: text };
  if (keyboard) data.reply_markup = keyboard;
  return tg("sendMessage", data);
}

/* =========
   ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
========= */
function priceText(price) {
  return price > 0 ? Number(price).toLocaleString("ru-RU") + " ₽" : "цена уточняется";
}

function giftTitle(g) {
  return (g.emoji ? g.emoji + " " : "") + g.name + " — " + g.stars + " звёзд (" +
    Number(g.price).toLocaleString("ru-RU") + " ₽)";
}

function paymentsText() {
  if (!PAYMENTS || !PAYMENTS.length) return "Реквизиты уточняйте в поддержке.";
  return PAYMENTS.map(function(p) {
    return (
      "🏦 Банк: " + p.bank + "\n" +
      "📱 Номер: " + p.phone +
      (p.recipient ? "\n👤 Получатель: " + p.recipient : "")
    );
  }).join("\n\n");
}

/* =========
   ГЛАВНОЕ МЕНЮ
========= */
function mainKeyboard() {
  return {
    inline_keyboard: [
      [{ text: "🛍 Открыть сайт-каталог", url: CATALOG_URL }],
      [{ text: "⭐️ Купить звёзды", callback_data: "stars" }],
      [{ text: "💎 Купить NFT-подарки", callback_data: "nft" }],
      [{ text: "🎁 Купить подарки Telegram", callback_data: "gifts" }],
      [{ text: "🎧 Поддержка", callback_data: "support" }]
    ]
  };
}

function backKeyboard() {
  return {
    inline_keyboard: [
      [{ text: "⬅️ Назад в каталог", callback_data: "main" }]
    ]
  };
}

/* =========
   УВЕДОМЛЕНИЕ АДМИНИСТРАТОРУ (Telegram)
========= */
async function notifyAdmin(user, productText) {
  if (!ADMIN_CHAT_ID || ADMIN_CHAT_ID.includes("ВСТАВЬ")) return;
  const username = user.username ? "@" + user.username : user.first_name || "Без имени";
  const message =
    "🛍 НОВАЯ ЗАЯВКА VANORMOS (бот)\n\n" +
    "👤 Пользователь: " + username + "\n" +
    "🆔 Telegram ID: " + user.id + "\n" +
    "📦 Товар: " + productText;
  try {
    await send(ADMIN_CHAT_ID, message);
  } catch (error) {
    console.error("Ошибка уведомления администратора:", error);
  }
}

/* =========
   ПЕРЕДАЧА ЗАКАЗА В АДМИНКУ САЙТА
   (появляется в /admin → Заявки с пометкой «бот»)
========= */
async function sendOrderToPanel(user, itemName, price, userText) {
  if (!(price > 0)) return null;
  const contact = user.username
    ? "@" + user.username
    : (user.first_name || "Без имени") + " (id " + user.id + ")";
  try {
    const response = await fetch(CATALOG_URL.replace(/\/+$/, "") + "/api/bot/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        item_name: itemName,
        price_rub: price,
        method: "СБП",
        contact: contact,
        comment: "Заказ из Telegram-бота. TG ID: " + user.id + ". " + (userText || ""),
        tg_user_id: user.id,
        tg_username: user.username || ""
      })
    });
    const data = await response.json();
    if (data.ok) return data.order_id;
    console.error("Админка отклонила заказ:", data);
  } catch (error) {
    console.error("Ошибка отправки заказа в админку:", error);
  }
  return null;
}

/* =========
   КОМАНДЫ
========= */
async function onMessage(message) {
  const chatId = message.chat.id;
  const text = message.text || "";

  if (/^\/start(?:@\w+)?(?:\s|$)/i.test(text)) {
    await send(
      chatId,
      "👑 Добро пожаловать в Vanormos!\n\n" +
      "Здесь ты можешь приобрести Telegram Stars, " +
      "NFT-подарки и другие подарки Telegram за рубли.\n\n" +
      "Выбери раздел в каталоге или открой сайт:"
    );
    await send(chatId, "🛍 КАТАЛОГ VANORMOS\n\nВыбери нужный раздел:", mainKeyboard());
    return;
  }

  if (/^\/menu(?:@\w+)?(?:\s|$)/i.test(text)) {
    await send(chatId, "🛍 Каталог Vanormos:", mainKeyboard());
    return;
  }

  if (/^\/support(?:@\w+)?(?:\s|$)/i.test(text)) {
    await showSupport(chatId);
    return;
  }

  if (/^\/help(?:@\w+)?(?:\s|$)/i.test(text)) {
    await send(
      chatId,
      "ℹ️ Помощь Vanormos\n\n" +
      "• /start — главное меню\n" +
      "• /menu — каталог\n" +
      "• /support — поддержка\n\n" +
      "Оплата — в рублях на наши номера и банки.",
      mainKeyboard()
    );
    return;
  }

  await send(chatId, "Выбери нужный раздел в каталоге:", mainKeyboard());
}

/* =========
   ПОКУПКА ЗВЁЗД
========= */
async function showStars(chatId) {
  const rows = STARS.map(function(item, index) {
    return [
      {
        text: "⭐ " + item.name + " — " + priceText(item.price),
        callback_data: "star_" + index
      }
    ];
  });
  rows.push(backKeyboard().inline_keyboard[0]);
  await send(
    chatId,
    "⭐️ ПОКУПКА TELEGRAM STARS (за рубли)\n\nВыбери нужное количество:",
    { inline_keyboard: rows }
  );
}

/* =========
   ПОКУПКА NFT
========= */
async function showNFT(chatId) {
  const keyboard = {
    inline_keyboard: [
      [{ text: "💎 Открыть NFT-каталог на сайте", url: CATALOG_URL }],
      [{ text: "⬅️ Назад в каталог", callback_data: "main" }]
    ]
  };
  await send(
    chatId,
    "💎 NFT-ПОДАРКИ VANORMOS\n\n" +
    "В нашем каталоге ты можешь посмотреть доступные " +
    "коллекционные подарки Telegram и выбрать подходящий.\n\n" +
    "Нажми кнопку ниже — сайт откроется сразу.",
    keyboard
  );
}

/* =========
   ПОКУПКА ПОДАРКОВ TELEGRAM (за рубли)
========= */
async function showGifts(chatId) {
  const rows = GIFTS.map(function(item, index) {
    return [
      {
        text: giftTitle(item),
        callback_data: "gift_" + index
      }
    ];
  });
  rows.push(backKeyboard().inline_keyboard[0]);
  await send(
    chatId,
    "🎁 ПОДАРКИ TELEGRAM (за рубли)\n\n" +
    "Подарки Telegram, которые обычно покупаются за звёзды.\n" +
    "Выбери интересующий подарок:",
    { inline_keyboard: rows }
  );
}

/* =========
   ПОДДЕРЖКА
========= */
async function showSupport(chatId) {
  const keyboard = { inline_keyboard: [] };
  if (SUPPORT_USERNAME && !SUPPORT_USERNAME.includes("ВСТАВЬ")) {
    keyboard.inline_keyboard.push([
      {
        text: "💬 Написать в поддержку",
        url: "https://t.me/" + SUPPORT_USERNAME.replace("@", "")
      }
    ]);
  }
  keyboard.inline_keyboard.push(backKeyboard().inline_keyboard[0]);
  await send(
    chatId,
    "🎧 ПОДДЕРЖКА VANORMOS\n\n" +
    "Наша поддержка работает 24/7.\n\n" +
    "Если у тебя возник вопрос по заказу, оплате, " +
    "покупке звёзд или подарков — напиши нам.\n\n" +
    "Мы постараемся помочь тебе как можно быстрее.",
    keyboard
  );
}

/* =========
   ОФОРМЛЕНИЕ ВЫБОРА (звёзды/подарки)
========= */
async function concludeChoice(chatId, user, item, kind) {
  const productTitle = kind === "star"
    ? "⭐ Telegram Stars: " + item.name
    : giftTitle(item);
  const price = Number(item.price || 0);

  const orderId = await sendOrderToPanel(user, productTitle, price, item.name);
  await notifyAdmin(user, productTitle + " — " + priceText(price));

  let text =
    "🧾 ТВОЙ ВЫБОР\n\n" +
    "📦 " + productTitle + "\n" +
    "💰 Цена: " + priceText(price) + "\n\n";

  if (price > 0) {
    text +=
      "💳 ОПЛАТА В РУБЛЯХ — переведи " + priceText(price) + " на один из наших реквизитов:\n\n" +
      paymentsText() + "\n\n" +
      (orderId ? "Заявка №" + orderId + " создана.\n" : "") +
      "После перевода напиши в поддержку.";
  } else {
    text += "Стоимость уточнит поддержка. Напиши нам, чтобы оформить заказ.";
  }

  const keyboard = { inline_keyboard: [] };
  if (SUPPORT_USERNAME && !SUPPORT_USERNAME.includes("ВСТАВЬ")) {
    keyboard.inline_keyboard.push([
      {
        text: "💬 Написать в поддержку",
        url: "https://t.me/" + SUPPORT_USERNAME.replace("@", "")
      }
    ]);
  }
  keyboard.inline_keyboard.push(backKeyboard().inline_keyboard[0]);

  await send(chatId, text, keyboard);
}

/* =========
   ОБРАБОТКА КНОПОК
========= */
async function onCallback(query) {
  const chatId = query.message.chat.id;
  const data = query.data;
  const user = query.from;

  await tg("answerCallbackQuery", { callback_query_id: query.id });

  if (data === "main") {
    await send(chatId, "🛍 КАТАЛОГ VANORMOS:", mainKeyboard());
    return;
  }
  if (data === "stars") { await showStars(chatId); return; }
  if (data === "nft") { await showNFT(chatId); return; }
  if (data === "gifts") { await showGifts(chatId); return; }
  if (data === "support") { await showSupport(chatId); return; }

  if (data.startsWith("star_")) {
    const index = Number(data.replace("star_", ""));
    const item = STARS[index];
    if (!item) return;
    await concludeChoice(chatId, user, item, "star");
    return;
  }

  if (data.startsWith("gift_")) {
    const index = Number(data.replace("gift_", ""));
    const item = GIFTS[index];
    if (!item) return;
    await concludeChoice(chatId, user, item, "gift");
    return;
  }
}

/* =========
   CLOUDFLARE WORKER
========= */
export default {
  async fetch(request) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return new Response("Vanormos Bot is running!");
    }

    if (request.method !== "POST" || url.pathname !== "/webhook") {
      return new Response("Not found", { status: 404 });
    }

    const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
    if (secret !== WEBHOOK_SECRET) {
      return new Response("Unauthorized", { status: 401 });
    }

    try {
      const update = await request.json();
      if (update.message) await onMessage(update.message);
      if (update.callback_query) await onCallback(update.callback_query);
      return new Response("OK");
    } catch (error) {
      console.error("VANORMOS ERROR:", error);
      return new Response("Bot error", { status: 500 });
    }
  }
};
