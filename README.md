# Anichin API — Render.com Edition

API scraper anichin.moe (FastAPI) siap deploy ke Render.com.

## Kenapa Render (vs Vercel)
Vercel serverless kena Cloudflare JS challenge ("Just a moment...") dari IP datacenter.
Di Render prosesnya **persistent**, jadi:
- Cookie `cf_clearance` dari browser bisa kept warm
- Headless Chromium (Playwright) bisa jalan sebagai fallback kalau IP kena challenge
- Cache beneran kepake lintas request

## Strategi fetch (tiered)
1. `curl_cffi` impersonate Chrome — cepat, biasanya cukup
2. `Playwright` headless Chromium — fallback kalau Cloudflare kasih JS challenge;
   cookie hasil render disinkron ke session requests biar request berikutnya lolos

## Deploy MANUAL via dashboard (paling gampang)
1. Bikin repo GitHub baru (misal `anichin-api`), upload semua file di folder ini
2. Buka https://dashboard.render.com → **New** → **Web Service**
3. Connect repo GitHub-nya
4. Render otomatis detect **Docker** runtime (dari Dockerfile). Kalau nggak:
   - Language: `Docker`
   - Health Check Path: `/`
5. Klik **Deploy Free Web Service** → tunggu build ~3-5 menit (playwright + chromium)
6. API live di `https://anichin-api.onrender.com` (ganti nama sesuai service lu)

## Deploy FULL AUTO via API key
1. Render dashboard → https://dashboard.render.com/u/settings/keys → **Create API Key** (格式 `rand_...`)
2. Kasih key-nya ke Hermes, plus GitHub token (buat bikin repo + push)
3. Hermes yang deploy semuanya via Render API

## Deploy NATIVE PYTHON (tanpa Docker, kalau mau lebih enteng)
- Language: `Python 3`
- Build Command: `pip install -r requirements.txt && playwright install chromium`
- Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
(Catatan: runtime native kadang kurang system deps buat chromium — Docker lebih aman.)

## Catatan Free Tier
- 750 instance hours/bulan (cukup buat 1 service nyala sebulan)
- Spin down setelah 15 menit idle → request pertama setelah idle lambat (~50 detik)
- Region: Singapore (udah di-set di render.yaml)

## Endpoints
- `GET /` — info + daftar endpoint
- `GET /latest?page=1` — update terbaru
- `GET /search?q=judul` — pencarian
- `GET /genres` — daftar genre
- `GET /genre/{slug}?page=1` — anime per genre
- `GET /series?page=1&type=&status=&order=` — katalog series
- `GET /series/{slug}` — detail series + daftar episode
- `GET /anime/{slug}` — detail anime + server embed (Base64 options di-decode)

## Test lokal
```
pip install -r requirements.txt
python3 -m uvicorn main:app --host 127.0.0.1 --port 8001
# buka http://127.0.0.1:8001/latest
```