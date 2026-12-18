# Security

Please do not report a security problem in a public issue. Use GitHub's private reporting instead: the **Security** tab of this repository → **Report a vulnerability**. You will get an answer there.

What matters most here is the central report server (`central/`), which has sign-in, passwords, sessions and keys for the systems that send to it, and anything that could make a computer send more than numbers and hashed ids: a project name, a folder path or a session title. The tool never reads Claude Code's sign-in and makes no request to Anthropic, and the local viewer answers only on 127.0.0.1; a way around any of these is a security problem too.

**Claude Code's sign-in, before 2026-12-17.** From 2026-10-24 the tool fetched the official weekly-limit percentage and the list of Claude Code cloud sessions from `api.anthropic.com` with the sign-in Claude Code keeps on the computer (`fetch_usage` and `fetch_cloud`, off by default from 2026-12-10). Anthropic's terms allow the sign-in of a Free, Pro or Max account to be used only by Claude Code and claude.ai, so both were removed on 2026-12-17. If you run an older copy, `git pull` in its folder, on every computer that runs it, and delete `data/fetched-usage.json`.

Only the latest commit on `main` is supported; fixes are not backported.

## به فارسی

لطفاً مشکل امنیتی را در یک issue عمومی ننویسید. از گزارش خصوصی گیت‌هاب استفاده کنید: زبانهٔ **Security** همین مخزن و سپس **Report a vulnerability**. پاسخ در همان‌جا داده می‌شود.

مهم‌ترین بخش سرور گزارش مرکزی (`central/`) است، با ورود، گذرواژه‌ها و کلید سیستم‌ها، و هر راهی که رایانه‌ای را وادار کند چیزی بیش از عدد و شناسهٔ درهم‌شده بفرستد: نام پروژه، مسیر پوشه یا عنوان نشست. ابزار ورود Claude Code به حساب را نمی‌خواند و هیچ درخواستی به Anthropic نمی‌فرستد، و برنامهٔ نمایش فقط روی 127.0.0.1 پاسخ می‌دهد؛ راهی برای دور زدن هر کدام از این‌ها هم مشکل امنیتی است.

**ورود Claude Code به حساب، پیش از ۲۶ آذر ۱۴۰۵.** از ۲ آبان ۱۴۰۵ ابزار عدد رسمی سقف هفتگی و فهرست نشست‌های ابری Claude Code را با ورودی که Claude Code روی رایانه نگه می‌دارد از `api.anthropic.com` می‌گرفت (`fetch_usage` و `fetch_cloud`، از ۱۹ آذر به‌طور پیش‌فرض خاموش). شرایط Anthropic به کار بردن ورود حساب‌های رایگان، Pro و Max را فقط برای خود Claude Code و claude.ai اجازه می‌دهد، پس هر دو در ۲۶ آذر ۱۴۰۵ برداشته شدند. اگر جایی نسخهٔ قدیمی‌تر اجرا می‌شود، روی هر رایانه در پوشهٔ ابزار `git pull` بزنید و فایل `data/fetched-usage.json` را پاک کنید.

فقط آخرین commit شاخهٔ `main` پشتیبانی می‌شود.
