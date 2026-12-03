# Security

Please do not report a security problem in a public issue. Use GitHub's private reporting instead: the **Security** tab of this repository → **Report a vulnerability**. You will get an answer there.

What matters most here is the central report server (`central/`), which has sign-in, passwords, sessions and keys for the systems that send to it, and anything that could make a computer send more than numbers and hashed ids: a project name, a folder path, a session title or Claude Code's sign-in token. The local tool reads that token only to call `api.anthropic.com`, and the local viewer answers only on 127.0.0.1; a way around either is a security problem too.

Only the latest commit on `main` is supported; fixes are not backported.

## به فارسی

لطفاً مشکل امنیتی را در یک issue عمومی ننویسید. از گزارش خصوصی گیت‌هاب استفاده کنید: زبانهٔ **Security** همین مخزن و سپس **Report a vulnerability**. پاسخ در همان‌جا داده می‌شود.

مهم‌ترین بخش سرور گزارش مرکزی (`central/`) است، با ورود، گذرواژه‌ها و کلید سیستم‌ها، و هر راهی که رایانه‌ای را وادار کند چیزی بیش از عدد و شناسهٔ درهم‌شده بفرستد: نام پروژه، مسیر پوشه، عنوان نشست یا توکن ورود Claude Code. ابزار محلی این توکن را فقط برای درخواست به `api.anthropic.com` می‌خواند و برنامهٔ نمایش فقط روی 127.0.0.1 پاسخ می‌دهد؛ راهی برای دور زدن هر کدام هم مشکل امنیتی است.

فقط آخرین commit شاخهٔ `main` پشتیبانی می‌شود.
