# M2 — Kiruvchi ovozli qo'ng'iroq

Asterisk Caller ID va audio oqimini workerga uzatadi. Gemini Live o'zbekcha
gapiradi, katalogdan mahsulotlarni topadi va mijoz roziligidan keyin mahsulotlar
bilan qoralama yozadi. Qoralama `DRAFT` holatida saqlanadi. Tovarni band qilish,
to'lov olish va yakuniy tasdiqlash keyingi ishga kiradi.

## Ovoz workerini ishga tushirish

1. Python 3.12 muhitida `pip install '.[dev,voice]'` buyrug'ini bajaring.
2. PostgreSQL'ni tayyorlang va `python manage.py migrate` buyrug'ini bajaring.
   Katalogda kamida bitta faol mahsulot va mavjudligini tekshirish uchun uning
   ombor qoldig'i bo'lsin.
3. Loyiha `.env` faylida `GEMINI_API_KEY` ni sozlang. Ishlatiladigan model
   `GEMINI_LIVE_MODEL` orqali tanlanadi. Standart qiymat `gemini-3.8-live`.
4. Loyiha ildizidan `python -m telephony_bridge` buyrug'ini ishga tushiring.

## Asterisk 22

Asterisk va Python workeri bitta hostda ishlaydi. Ulanishlar
`127.0.0.1:4573` (FastAGI) va `127.0.0.1:9092` (AudioSocket) orqali amalga
oshadi. Portlarni o'zgartirsangiz, dialplan va worker sozlamalarini moslang.

1. `res_agi.so`, `res_audiosocket.so` va `app_audiosocket.so` modullarini yuklang.
2. `deploy/asterisk/extensions_call_operator.conf` faylini Asterisk
   konfiguratsiya papkasiga qo'ying va `extensions.conf` ichiga
   `#include "extensions_call_operator.conf"` qatorini qo'shing.
3. Autentifikatsiya qilingan PJSIP trunkining kiruvchi DID qoidasi
   `Goto(call-operator,s,1)` ni chaqirsin. SIP provayderingiz tasdiqlagan
   Caller ID kelishini tekshiring. Dialplanni `dialplan reload` bilan
   yangilang.
4. Tashqaridan telefon qiling. Katalogdagi mahsulotni so'rang, miqdorini ayting
   va qoralamani saqlashga rozilik bering. Operator qoralama raqamini aytgach,
   bazada tegishli mijoz, `VOICE` kanali, `DRAFT` holati va buyurtma
   qatorlari yozilganini tekshiring.

Caller ID yashirin yoki mahalliy telefon formatiga mos kelmasa, katalogdan
qidirish ishlaydi va qoralama yaratish uchun raqam ko'rinadigan holda qayta
qo'ng'iroq qilish so'raladi. Bir qo'ng'iroqda bitta qoralama saqlanadi.
Worker audio va transkriptni diskka yozmaydi.

## Mahalliy tekshiruv

`python -m pytest tests/test_voice_flow.py --no-cov` FastAGI va AudioSocket
freymlari, Gemini SDK orqali WebSocket xabarlari, Django amallari va PostgreSQL
yozuvlarini tekshiradi. Model javoblari mahalliy sinov serveridan olinadi. Haqiqiy ovoz sifati
va 20 daqiqalik qo'ng'iroq barqarorligi SIP trunk va Gemini kaliti bilan
alohida tekshiriladi.
