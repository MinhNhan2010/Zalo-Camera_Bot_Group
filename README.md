# Zalo-Camera_Bot_Group

Giải pháp tích hợp **Zalo Bot Platform** (`https://bot-api.zaloplatforms.com`) cho **nhóm chat camera an ninh** với 2 chế độ độc lập trong cùng một repository:

1. **Standalone Python / Docker Service (`zalo_camera_bot/`)**: Kết nối trực tiếp camera Hikvision (ISAPI Digest), Dahua (CGI), RTSP (`ffmpeg`), Frigate NVR hoặc thư mục ảnh local/FTP vào nhóm Zalo, kèm webhook nhận cảnh báo chuyển động (`/api/alert`, `/api/frigate`).
2. **Home Assistant Custom Component (`custom_components/zalo_bot/`)**: Cài đặt trực tiếp qua **HACS**, khắc phục toàn bộ 5 điểm hạn chế từ `nhok3296/zalo-bot-ha` (coordinator dùng chung cho nhiều nhóm, phân tích `@Bot Name /lệnh`, tải ảnh LAN `http://` tự động + nhận diện MIME magic-byte, `iot_class: cloud_polling` + hỗ trợ Webhook, `send_file` / `send_camera_snapshot` / `send_chat_action` / `text_styles` UTF-16).

---

## Kiến trúc tổng thể

```mermaid
flowchart LR
    subgraph Cameras["Nguồn Camera / NVR"]
        HK["Hikvision ISAPI (Digest)"]
        DH["Dahua CGI (Basic/Digest)"]
        RTSP["RTSP (ffmpeg snapshot & MP4)"]
        FR["Frigate NVR (Events/Clips)"]
        HA_CAM["HA camera.* Entities"]
    end

    subgraph Core["Zalo-Camera_Bot_Group"]
        SA["Standalone Service (zalo_camera_bot)"]
        HA["HA Custom Component (custom_components/zalo_bot)"]
        GATE["Cooldown / Mute / Quota Gate"]
    end

    subgraph Zalo["Zalo Bot Platform"]
        API["bot-api.zaloplatforms.com (POST)"]
        GRP["Nhóm Chat Zalo (@Bot Camera)"]
    end

    HK & DH & RTSP & FR --> SA --> GATE --> API
    HA_CAM --> HA --> GATE
    API <-->|"Polling (getUpdates) hoặc Webhook (X-Bot-Api-Secret-Token)"| GRP
```

---

## Những cải tiến kỹ thuật cốt lõi so với `nhok3296/zalo-bot-ha`

| Hạng mục | Trước (`zalo-bot-ha`) | Đã nâng cấp (`Zalo-Camera_Bot_Group`) |
| :--- | :--- | :--- |
| **1 Bot cho nhiều Nhóm Zalo** | Mỗi config entry mở một vòng lặp `getUpdates` riêng → tranh chấp (race condition) nuốt tin nhắn giữa các nhóm | `ZaloBotCoordinator` dùng **duy nhất 1 poller hoặc 1 webhook route cho mỗi `bot_id`**, sau đó định tuyến sự kiện về đúng nhóm theo `chat.id` |
| **Lệnh `/command` trong Nhóm** | Chỉ parse khi `text.startswith("/")` → `@Bot Camera /cam1` bị mất lệnh | Tự động strip tiền tố `@Bot Name` (kể cả có dấu cách) trước khi tách `/command` và `args` |
| **Gửi ảnh nội bộ LAN & MIME** | Đẩy thẳng URL `http://192.168.1.x/...` sang Zalo (bị từ chối) và gán cứng `application/octet-stream` (dễ lỗi `424`) | Kiểm tra URL HTTPS công khai (chặn `http://`, `localhost`, `.local`, IP private RFC1918); URL nội bộ tự tải về RAM (<=10MB) rồi upload `multipart/form-data` kèm nhận diện MIME bằng magic bytes (`image/jpeg`, `image/png`, `image/webp`) |
| **Chế độ nhận tin & `iot_class`** | Khai báo sai `cloud_push`, chỉ có polling | Khai báo đúng `cloud_polling`, hỗ trợ cả **Long Polling** và **Webhook** (xác thực hằng thời gian `hmac.compare_digest` với header `X-Bot-Api-Secret-Token`, không tự xóa webhook khi restart) |
| **API mở rộng & bảo vệ Quota** | Chỉ có `sendMessage`, `sendPhoto`, `getUpdates` | Bổ sung `sendFile` (MP4/PDF <=50MB), `sendChatAction`, `text_styles` màu (tính offset **UTF-16 code unit** chuẩn cho emoji như `🚨`), `setWebhook`/`deleteWebhook`/`getWebhookInfo`/`testWebhook`, cooldown chống spam & lệnh `/mute` |

---

## Bước chuẩn bị chung: Tạo Zalo Bot & mời vào nhóm

1. Mở Zalo trên điện thoại → tìm OA **Zalo Bot Manager** → mở Mini App **Zalo Bot Creator**.
2. Tạo Bot (tên bắt buộc bắt đầu bằng `Bot `, ví dụ `Bot Camera`) và lưu **Bot Token** (`{bot_id}:{secret_key}`).
3. Bật quyền cho Bot tham gia nhóm (`can_join_groups`) và vào mục **Mời Bot vào nhóm** để gửi link vào nhóm Zalo, nhờ trưởng nhóm nhấn xác nhận.
4. Quy tắc tương tác nhóm của Zalo: Bot **chỉ nhận tin nhắn** khi thành viên **gõ `@Bot Camera ...`** hoặc **Trả lời (Reply)** trực tiếp tin nhắn của Bot.

---

## Chế độ 1: Standalone Python / Docker Service

### 1.1. Lấy `chat_id` của nhóm nhanh chóng

```bash
python3 -m zalo_camera_bot --detect-chat-id --token "123456789:your_secret_key"
```

Sau đó vào nhóm Zalo gõ `@Bot Camera xin chào` hoặc Reply tin nhắn của bot.

### 1.2. Cấu hình & chạy bằng Docker Compose

```bash
cp .env.example .env
cp config.example.yaml config.yaml
# Chỉnh sửa .env và config.yaml theo thông tin bot & camera của bạn
docker compose up -d --build
```

Kiểm tra sức khỏe dịch vụ:

```bash
curl http://localhost:8080/health
```

### 1.3. Các lệnh tương tác trong Nhóm Zalo

Trong nhóm có thể gõ `@Bot Camera <lệnh>` hoặc Reply tin nhắn của Bot với `<lệnh>`:

- `/help` — Xem hướng dẫn sử dụng
- `/cams` (hoặc `/list`) — Liệt kê camera đang bật kèm alias
- `/cam <tên>` hoặc `/snap <tên>` — Chụp nhanh 1 camera (hỗ trợ gõ tắt theo `id` hoặc `aliases`, ví dụ `/cong_truoc`, `/cong`, `/cam1`)
- `/all` — Chụp đồng thời tất cả camera (song song tối đa 4 luồng)
- `/clip <tên> [giây]` — Quay đoạn clip MP4 ngắn từ camera RTSP và gửi qua `sendFile`
- `/status` — Xem chế độ nhận tin, uptime, số lượng ảnh/file đã gửi và số cảnh báo bị chặn do cooldown/mute
- `/mute [phút]` — Tạm tắt cảnh báo chuyển động (mặc định 30 phút, kiểm tra `admin_user_ids` nếu cấu hình)
- `/unmute` — Bật lại cảnh báo chuyển động
- `/id` — In ra `Chat ID` của nhóm và `User ID` của người gửi

### 1.4. Gửi cảnh báo chuyển động qua HTTP API

- **Generic Alert Webhook (`POST /api/alert`)** — Hỗ trợ JSON hoặc `multipart/form-data` (đính kèm field `photo`):
  ```bash
  curl -X POST http://localhost:8080/api/alert \
    -H "Content-Type: application/json" \
    -H "X-Alert-Token: change_me_alert_secret" \
    -d '{
      "camera": "cong_truoc",
      "title": "🚨 Phát hiện người ở cổng",
      "message": "Cảm biến chuyển động kích hoạt!",
      "level": "critical",
      "include_snapshot": true,
      "include_clip": false
    }'
  ```
- **Frigate NVR Webhook (`POST /api/frigate`)**: Nhận trực tiếp payload chuẩn của Frigate (`type: "new"` gửi snapshot kèm mức cảnh báo đỏ cho `person`, `type: "end"` gửi clip MP4 sự kiện qua `sendFile`).
- **Zalo Bot Webhook (`POST /zalo/webhook`)**: Khi `mode: webhook`, dịch vụ tự gọi `setWebhook` lúc khởi động và xác thực header `X-Bot-Api-Secret-Token` bằng `hmac.compare_digest`.

---

## Chế độ 2: Home Assistant Custom Component (HACS)

Thư mục `custom_components/zalo_bot/` hoàn toàn độc lập (`requirements: []`, không import từ `zalo_camera_bot/`), tương thích cài đặt trực tiếp qua **HACS**.

### 2.1. Cài đặt

1. Vào **HACS → Integrations → Custom repositories**, thêm URL repo này với loại **Integration**.
2. Cài đặt **Zalo Camera Bot** (hoặc copy thủ công thư mục `custom_components/zalo_bot` vào `/config/custom_components/zalo_bot`).
3. Khởi động lại Home Assistant → **Settings → Devices & Services → Add Integration → Zalo Camera Bot**.
4. Nhập **Bot Token** (để trống `chat_id` nếu muốn tự động bắt từ nhóm trong 15 giây).
5. Trong **Configure (Options)**, bạn có thể bật:
   - **Mode**: `polling` hoặc `webhook` (HTTPS + secret 8–256 ký tự).
   - **Enable built-in `/cams` and `/snap` group commands**: Trả lời trực tiếp ảnh từ mọi entity `camera.*` trong Home Assistant.
   - **Default camera snapshot cooldown (seconds)**: Chống bão cảnh báo.

### 2.2. Ví dụ Automation YAML

**Chụp ảnh trực tiếp từ thực thể `camera.*` (từ RAM, không cần ghi file ra `/config/www/`):**
```yaml
action: zalo_bot.send_camera_snapshot
data:
  entity_id: camera.cong_truoc
  caption: "🚨 Phát hiện chuyển động ở cổng trước!"
  cooldown_seconds: 60
  send_chat_action: true
```

**Gửi cảnh báo tô màu đỏ bằng Zalo `text_styles` (chuẩn UTF-16):**
```yaml
action: zalo_bot.send_message
data:
  title: "🚨 CẢNH BÁO XÂM NHẬP"
  message: "Cửa chính đang mở khi bật chế độ an ninh!"
  alert_level: critical
```

**Gửi clip `.mp4` hoặc file log (phải nằm trong `allowlist_external_dirs`):**
```yaml
action: zalo_bot.send_file
data:
  file: "/config/www/clips/front_gate.mp4"
  caption: "Video sự kiện cổng trước"
```

---

## Kiểm thử & Phát triển

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v
```
