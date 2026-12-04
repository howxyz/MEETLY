# Meetly — محاضر الاجتماعات

[English version of this file](README.md)

موقع عام: أي حد بيسجل دخول بحساب Google، بيرفع تسجيل اجتماع (من جهازه أو رابط Google Drive)،
وبيوصل المحضر للحضور بالإيميل، وبيقدر يسأل عن أي اجتماع (أو عن كلهم مع بعض).

## كيف بيشتغل

```
المتصفح (web/ → Next.js)  ←→  الباك إند FastAPI (app/main.py)  ←→  قاعدة البيانات (Firestore أو ملفات data/)
                                │
                                └→ العامل بالخلفية (app/worker.py):
                                   الفيديو → Gemini (نص) → GPT-6 Luna (محضر) → PDF بهوية Meetly بالإيميل
                                                                              → فهرس البحث (app/index.py)
```

| الملف | شو بيعمل |
|---|---|
| `web/` | الواجهة (تصميم «ديوان Meetly»): Next.js + GSAP + Lenis |
| `web/app/page.js` | الصفحة الرئيسية بالمشاهد الستة |
| `web/app/login`, `meetings`, `new`, `chat`, `privacy` | تسجيل الدخول، الأرشيف والمحضر، مجلس جديد، اسأل الكاتب، الخصوصية |
| `web/lib/i18n.js` | كل النصوص عربي/إنجليزي |
| `web/app/globals.css`, `landing.css`, `app.css` | التصميم (الألوان والخطوط والملمس) |
| `web/out/` | **الموقع جاهز** بعد البناء: هاد اللي بيعرضه FastAPI |
| `app/main.py` | الباك إند: تسجيل الدخول وكل الـ API، وبيعرض صفحات `web/out` |
| `app/worker.py` | معالجة الاجتماع بالخلفية |
| `app/ai.py` | Gemini للتفريغ و Luna للمحضر والأسئلة |
| `app/index.py` | فهرس البحث عبر كل الاجتماعات (تقطيع + embeddings + بحث هجين) |
| `app/backfill.py` | يفهرس الاجتماعات القديمة: `python -m app.backfill` |
| `app/store.py` | حفظ الاجتماعات (Firestore على Google، أو ملفات على جهازك) |
| `app/blobs.py` | تخزين الفيديوهات المرفوعة مؤقتاً |
| `app/mailer.py` | إرسال المحضر PDF بالإيميل باسم Meetly |
| `app/pdf.py` + `app/fonts/` | ملف PDF للمحضر بهوية Meetly (عربي وإنجليزي) |
| `deploy.sh` + `Dockerfile` | النشر على Google Cloud (الـ Dockerfile بيبني الواجهة لحاله) |
| `colab_run.py` | تشغيل الموقع على Colab |

### الواجهة جاهزة ومبنية
فولدر `web/out` جاهز بالـ zip، فـ **Colab ما بيحتاج Node**. بس إذا عدّلت على التصميم بـ `web/`، لازم تعيد البناء مرة:

```bash
cd web
npm install      # أول مرة بس
npm run build    # بيكتب الموقع الجديد بـ web/out
```

على Colab بتقدر تعملها بخلية: `!cd web && npm install && npm run build`


---

## البحث عبر كل الاجتماعات

في الشات وضعين، وكل واحد بيشتغل بطريقة مختلفة **عن قصد**:

| الوضع | كيف بيجيب الجواب |
|---|---|
| اجتماع واحد | الـ transcript كامل بيروح للموديل. ما في أدق من هيك، فما في داعي لأي بحث. |
| «كل الاجتماعات» | محضر **كل** اجتماع + المقاطع اللي البحث رجّعها للسؤال الحالي. |

### ليش مش RAG على الاجتماع الواحد كمان؟

لأنه بيضر. ساعة اجتماع ≈ 13 ألف token، وبتدخل كاملة بالـ context. الـ retrieval بيرجّع مقاطع
وبيرمي الباقي، فأسئلة زي «لخّصلي الاجتماع» أو «شو كل القرارات» بتطلع ناقصة. الـ RAG بينفع لما
البيانات أكبر من الـ context — وهاد بيصير بس لما تجمع كل الاجتماعات مع بعض.

### وليش محضر كل اجتماع بيضل يروح كامل؟

هاي النقطة اللي الـ RAG العادي بيغلط فيها. السؤال الشمولي («شو تغيّر عبر الوقت؟») جوابه موزّع على
كل الاجتماعات، والـ retrieval ما بيجيبه. فالمحاضر (صغيرة) بتضل كلها موجودة وبتعطي الموديل الصورة
الكاملة، والمقاطع (كبيرة) بتجي بالبحث وبتعطيه كلام المتحدثين الحرفي مع الـ timestamps.

### شو في جوا الفهرس

ملف SQLite واحد بـ `DATA_DIR/index.db`، جنب الاجتماعات، فبينسخ احتياطياً معها:

- **التقطيع** على حدود المتحدثين — الـ transcript أصلاً فيه `[HH:MM:SS] الاسم:`، فكل مقطع بيعرف
  وقته ومين حكى فيه وأي قسم من `analysis.sections` هو فيه. ما في قطع بنص جملة.
- **بحث هجين**: embeddings للمعنى + FTS5 (مدمج بـ SQLite) للأسماء والأرقام والمصطلحات الحرفية،
  والنتيجتين بتتدمجوا بـ Reciprocal Rank Fusion. الـ embeddings لحالها ضعيفة بالأسماء والأرقام.
- **توسيع السياق**: كل نتيجة بتجي مع المقطع اللي قبلها واللي بعدها — الجواب كثير مرات بالسطر التالي.
- **التشابه** بالضرب المباشر بـ numpy، مش ANN index. يعني exact مش approximate: 50 ألف مقطع
  (~110 ساعة اجتماعات) = **25 مللي ثانية** للبحث. ANN بهاد الحجم بيضيف تعقيد بدون فايدة.
  لو وصلت مليون مقطع، هون بتفكر بـ `sqlite-vec` أو pgvector.

### التشغيل

الاجتماعات الجديدة بتنفهرس لحالها بآخر المعالجة. للاجتماعات اللي صارت قبل الميزة، على سيرفر AWS:

```bash
cd ~/meetly
C="sudo docker compose -f $PWD/aws/docker-compose.yml"

$C exec app python -m app.backfill --dry-run   # شوف شو رح يصير بدون تنفيذ
$C exec app python -m app.backfill             # الفهرسة
$C exec app python -m app.backfill --rebuild   # بعد تغيير EMBED_MODEL
```

على Colab أو محلياً (الكود شغال بنفس البايثون، بدون Docker):

```bash
python -m app.backfill
```

> بعد ما تحدّث الملفات على السيرفر، أعد البناء بـ `bash aws/setup.sh` — مش بـ `docker compose up`
> مباشرة، لأن `setup.sh` هو اللي بيضبط `SITE_HOST` و `MEETLY_DATA`.

| المتغيّر | الافتراضي | شو بيعمل |
|---|---|---|
| `EMBED_MODEL` | `text-embedding-3-small` | لو غيّرته لازم `--rebuild` (الـ vectors مش قابلة للمقارنة) |
| `RETRIEVE_K` | `14` | عدد المقاطع اللي بتروح للموديل بكل سؤال |
| `SEARCH_ENABLED` | `1` | `0` بيرجّع الشات للطريقة القديمة |

### لو الفهرس وقع

الفهرسة آخر خطوة بالمعالجة، وجوا `try/except` لحالها. يعني اجتماع تم تفريغه وتحضير محضره
وإرسال إيميله = اجتماع خلص، حتى لو الفهرسة فشلت. ووضع «كل الاجتماعات» بيرجع تلقائياً للطريقة
القديمة (حشو المحاضر والـ transcripts)، وبيقول للموديل أي اجتماعات مش مفهرسة عشان ما ينفي
معلومة هو ما شافها.

---

## 1) جرّبه على Colab أول

```python
from google.colab import drive
drive.mount('/content/drive')
%cd /content/drive/MyDrive/meeting-web
!pip install -q -r requirements.txt
%run colab_run.py
```

بيسألك عن المفاتيح، وبيطبعلك رابط. افتحه وسجل دخول بأي إيميل (هاد وضع تجربة).

- لتجرب إنك "مدعو"، افتح الرابط بنافذة خفية وسجل بإيميل واحد من الحضور.
- الرفع من الجهاز على Colab محدود بـ 100MB تقريباً (حد الرابط المؤقت). للفيديوهات الكبيرة استخدم رابط Drive.
  على Google Cloud ما في هالحد.

### 1-ب) خلّي الناس يجربوه من Colab بتسجيل Google حقيقي

رابط Cloudflare بيتغير كل مرة، و Google بدها رابط ثابت. فبنستخدم رابط ngrok الثابت (مجاني):

1. اعمل حساب على [ngrok.com](https://ngrok.com). من **Your Authtoken** انسخ الـ token، ومن **Domains** خذ الدومين المجاني (مثل `abc-xyz.ngrok-free.app`).
2. على [console.cloud.google.com](https://console.cloud.google.com) ← **Google Auth Platform**:
   - **Branding**: اسم التطبيق وإيميلك.
   - **Audience**: **External** ← **Publish app**.
   - **Clients** ← **Create client** ← **Web application** ← **Authorized redirect URIs**: `https://الدومين-تبعك.ngrok-free.app/auth/callback`
3. بـ Colab، من أيقونة المفتاح 🔑 (Secrets) ضيف 4 أسرار وفعّل لكل واحد **Notebook access**:
   `NGROK_AUTHTOKEN` ، `NGROK_DOMAIN` ، `GOOGLE_CLIENT_ID` ، `GOOGLE_CLIENT_SECRET`
4. شغّل `%run colab_run.py`. بيطلعلك الرابط الثابت، وأي حد بيقدر يعمل حساب بـ Google.

الموقع بيضل شغال طول ما خلية Colab شغالة. للتشغيل الدائم: الخطوة 3 (Google Cloud).

> الاجتماعات بتنحفظ بفولدر `data` جوا المشروع. إذا بدك تبلّش من الصفر (بدون اجتماعات التجربة)، احذف فولدر `data`.

### 1-ج) ملف الـ PDF للمحضر

الموقع بيعمل ملف PDF للمحضر لحاله بهوية Meetly (أسود وأحمر مع الشعار)، بدون Google Docs وبدون أي ربط إضافي.
بيوصل مرفق بالإيميل لكل الحضور، وبينزل من زر **PDF** بصفحة الاجتماع. إذا الاجتماع بالعربي، الملف بيطلع من اليمين لليسار.

### أسئلة الشات بوت بالإيميل
بالإيميل في أسئلة جاهزة من نفس الاجتماع. لما الشخص يكبس سؤال، بيسجل دخول (Google بيقترح نفس الإيميل اللي وصله المحضر)،
وبيرجع مباشرة على الشات بوت والسؤال بينسأل لحاله.

---

## 2) حضّر إيميل الموقع (مرة وحدة)

1. اعمل حساب Gmail جديد للموقع، مثلاً `meetingminutes.app@gmail.com`.
2. فعّل **2-Step Verification** عليه: myaccount.google.com ← Security.
3. روح على myaccount.google.com/apppasswords واعمل App Password، رح يطلعلك 16 حرف.
4. هدول بيكونوا `SMTP_USER` (الإيميل) و `SMTP_PASSWORD` (الـ 16 حرف).

الإيميل بيوصل للحضور باسم **Meetly**، وجواته مكتوب "From" اسم وإيميل الشخص اللي رفع الاجتماع.
ولما حدا يرد، الرد بيروح لإيميل الشخص نفسه.

Gmail بيسمح بحوالي 500 إيميل باليوم. لما يكبر الموقع، بنحوّل لخدمة إيميل بدومين خاص.

---

## 3) انشره على Google Cloud

**قبل:** لازم يكون عندك مشروع على [console.cloud.google.com](https://console.cloud.google.com) والـ Billing مفعّل
(اكبس **Start free** بالشريط فوق: $300 رصيد مجاني، وما بيسحب من البطاقة إلا إذا وافقت).
(في رصيد مجاني للحسابات الجديدة، والاستخدام الخفيف غالباً ضمن الحدود المجانية.)

1. افتح [Cloud Shell](https://shell.cloud.google.com): هو terminal بالمتصفح، ما بتحتاج تنزّل إشي.
2. ارفع ملف `meetly-diwan.zip` (من القائمة ⋮ ← Upload)، وبعدين:
   ```bash
   unzip meetly-diwan.zip && cd meeting-web
   gcloud config set project اسم-مشروعك
   cp deploy.env.example deploy.env
   nano deploy.env        # عبّي المفاتيح، وبعدين Ctrl+O ثم Enter ثم Ctrl+X
   bash deploy.sh
   ```
3. بالآخر بيطبعلك **رابط الموقع**.

### تسجيل الدخول بـ Google (بعد أول نشر)

1. افتح console.cloud.google.com ← **Google Auth Platform**:
   - **Branding**: اسم التطبيق وإيميلك.
   - **Audience**: اختار **External**.
   - **Audience** ← اكبس **Publish app** (بنطلب الاسم والإيميل بس، فما بيحتاج مراجعة من Google).
   - **Clients** ← **Create client** ← **Web application**.
     - **Authorized redirect URI**: الرابط اللي طبعه السكربت، مثلاً `https://meeting-app-xxxx.run.app/auth/callback`
2. انسخ **Client ID** و **Client secret** على `deploy.env`.
3. شغّل `bash deploy.sh` مرة ثانية.


### تحديث الموقع بعدين
أي تعديل على الكود أو على `deploy.env`: ارفع الملفات الجديدة وشغّل `bash deploy.sh`.

---

## الحدود والأمان

- كل مستخدم: لحد `MAX_MEETINGS_PER_DAY` اجتماع باليوم، وكل فيديو لحد `MAX_VIDEO_MINUTES` دقيقة.
- كل واحد بيشوف اجتماعاته واللي انعزم عليها بس.
- الفيديوهات بتنحذف بعد ما تتعالج (وبعد 3 أيام كحد أقصى لو فشلت).
- `deploy.env` فيه أسرارك. لا ترفعه على GitHub ولا تشاركه.
