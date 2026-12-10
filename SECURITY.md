# Security

Please do not report a security problem in a public issue. Use GitHub's private reporting instead: the **Security** tab of this repository → **Report a vulnerability**. You will get an answer there.

## OAuth Token Use – Terms of Service Violation (2026-12-10)

**A security issue was identified on 2026-12-10:** Earlier versions of this tool (before this date) included features that used your Claude Code OAuth access token to fetch usage statistics and cloud session data from `api.anthropic.com`. **This use of OAuth tokens in third-party tools violates Anthropic's Terms of Service** and has resulted in account suspensions.

**Status:** The problematic features (`fetch_usage` and `fetch_cloud`) are now **disabled by default** as of commit 2026-12-10. The tool now reads only local log files and the cached usage data that Claude Code itself writes.

**If you are using an older version:** Update immediately with `git pull`. Verify that `report-settings.json` contains `"fetch_usage": false` and `"fetch_cloud": false`.

**Background:** The implementation of these features was originally suggested and written by Claude (Anthropic's AI) in an earlier development session. However, this does not change the fact that the usage violated Terms of Service, and users who ran the tool with these features enabled may have had their accounts suspended.

## Other Security Concerns

What matters most here is the central report server (`central/`), which has sign-in, passwords, sessions and keys for the systems that send to it, and anything that could make a computer send more than numbers and hashed ids: a project name, a folder path, a session title or Claude Code's sign-in token. The local viewer answers only on 127.0.0.1; a way around this is a security problem too.

Only the latest commit on `main` is supported; fixes are not backported.

## به فارسی

لطفاً مشکل امنیتی را در یک issue عمومی ننویسید. از گزارش خصوصی گیت‌هاب استفاده کنید: زبانهٔ **Security** همین مخزن و سپس **Report a vulnerability**. پاسخ در همان‌جا داده می‌شود.

## استفاده از توکن OAuth – نقض شرایط استفاده (۱۴۰۵/۰۹/۲۰)

**یک مشکل امنیتی در ۱۴۰۵/۰۹/۲۰ شناسایی شد:** نسخه‌های قبلی این ابزار (پیش از این تاریخ) ویژگی‌هایی داشتند که از توکن دسترسی OAuth کد Claude برای گرفتن آمار مصرف و داده‌های نشست ابری از `api.anthropic.com` استفاده می‌کردند. **این استفاده از توکن‌های OAuth در ابزارهای شخص ثالث نقض شرایط استفادهٔ Anthropic است** و منجر به مسدود شدن حساب‌ها شده است.

**وضعیت:** ویژگی‌های مشکل‌ساز (`fetch_usage` و `fetch_cloud`) اکنون **به صورت پیش‌فرض غیرفعال** هستند (از commit تاریخ ۱۴۰۵/۰۹/۲۰). ابزار اکنون فقط فایل‌های لاگ محلی و داده‌های کش‌شدهٔ مصرف را که خود کد Claude می‌نویسد می‌خواند.

**اگر نسخهٔ قدیمی‌تر دارید:** فوراً با `git pull` به‌روز کنید. بررسی کنید که `report-settings.json` دارای `"fetch_usage": false` و `"fetch_cloud": false` است.

**پیشینه:** پیاده‌سازی این ویژگی‌ها در ابتدا توسط Claude (هوش مصنوعی Anthropic) در یک نشست توسعه قبلی پیشنهاد و نوشته شد. با این حال، این موضوع تغییری در این واقعیت نمی‌دهد که این استفاده نقض شرایط استفاده بوده و کاربرانی که ابزار را با این ویژگی‌های فعال اجرا کرده‌اند ممکن است حسابشان مسدود شده باشد.

## مسائل امنیتی دیگر

مهم‌ترین بخش سرور گزارش مرکزی (`central/`) است، با ورود، گذرواژه‌ها و کلید سیستم‌ها، و هر راهی که رایانه‌ای را وادار کند چیزی بیش از عدد و شناسهٔ درهم‌شده بفرستد: نام پروژه، مسیر پوشه، عنوان نشست یا توکن ورود Claude Code. برنامهٔ نمایش فقط روی 127.0.0.1 پاسخ می‌دهد؛ راهی برای دور زدن این هم مشکل امنیتی است.

فقط آخرین commit شاخهٔ `main` پشتیبانی می‌شود.
