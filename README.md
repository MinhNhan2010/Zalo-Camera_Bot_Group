# Zalo-Camera_Bot_Group (v2.1)

Giải pháp tích hợp **Zalo Bot Platform** (`https://bot-api.zaloplatforms.com`) cho **nhóm chat camera an ninh** với 2 chế độ độc lập trong cùng một repository:

1. **Standalone Python / Docker Service (`zalo_camera_bot/`)**: Kết nối trực tiếp camera Hikvision (ISAPI Digest), Dahua (CGI), RTSP (`ffmpeg`), Frigate NVR hoặc thư mục ảnh local/FTP vào nhóm Zalo, kèm webhook nhận cảnh báo chuyển động (`/api/alert`, `/api/frigate`), ghép ảnh lưới `/all`, AI Vision `/hoi`, lịch trình `/arm`–`/disarm`, Quota Guard lưu bền vững và giám sát camera online/offline.
2. **Home Assistant Custom Component (`custom_components/zalo_bot/`)**: Cài đặt trực tiếp qua **HACS** (`requirements: []`), kèm `notify.*`, `switch.*` (bật/tắt cảnh báo trên Dashboard), `sensor.*` (theo dõi quota gửi hàng tháng), dịch vụ `send_camera_snapshot`, `send_camera_collage`, `ask_camera`, và Automation Blueprint dựng sẵn.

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

    subgraph Core["Zalo-Camera_Bot_Group v2.1"]
        SA["Standalone Service (zalo_camera_bot)"]
        HA["HA Custom Component (custom_components/zalo_bot)"]
        VIS["AI Vision (Gemini 3.6 Flash / OpenAI / Ollama)"]
        COL["Collage Grid & Overlay (Pillow)"]
        GATE["Schedule / Mute / Quota Guard / Cooldown"]
    end

    subgraph Zalo["Zalo Bot Platform"]
        API["bot-api.zaloplatforms.com (POST)"]
        GRP["Nhóm Chat Zalo (@Bot Camera)"]
    end

    HK & DH & RTSP & FR --> SA
    SA --> VIS & COL & GATE --> API
    HA_CAM --> HA --> VIS & COL & GATE
    API <-->|"Polling (getUpdates) hoặc Webhook (X-Bot-Api-Secret-Token)"| GRP
```

---

## Tính năng mới trong v2.1

* **Ghép ảnh lưới đa camera (Grid Collage) & nén ảnh tối ưu**: Lệnh `/all` tự động ghép toàn bộ camera thành **1 ảnh tổng quan duy nhất** (đóng dấu tên camera tiếng Việt + thời gian + ô đỏ `OFFLINE / LỖI KẾT NỐI` nếu camera mất tín hiệu), tiết kiệm 75%–85% quota tháng. Gõ `/all full` nếu cần xem ảnh lẻ độ phân giải gốc.
* **Vẽ khung Bounding Box (`boxes`) & resize 4K**: `/api/alert` hỗ trợ truyền `boxes: [{"box": [ymin, xmin, ymax, xmax], "label": "person 94%"}]` (chuẩn hóa `0..1` hoặc tọa độ pixel).
* **AI Vision (Gemini 3.6 Flash / OpenAI / Ollama tương thích)**:
  * Hỏi đáp trực tiếp ảnh camera bằng tiếng Việt: `@Bot Camera /hoi cong Có ai đứng trước cổng không?`
  * Mô tả tự nhiên cảnh báo chuyển động & **lọc báo động giả** (`IGNORE:` khi chỉ là cây rung gió, mưa, bóng đèn xe).
* **Giám sát sức khỏe camera (`health_monitor`)**: Phát hiện camera mất tín hiệu sau `failure_threshold` lần liên tiếp → gửi cảnh báo đỏ `critical` vào nhóm Zalo, và gửi ảnh + báo xanh `ok` khi camera kết nối lại.
* **Quota Guard lưu bền vững & Lịch trình an ninh**: Lưu bộ đếm tin nhắn theo tháng (`YYYY-MM`) vào `/app/data/state.json`, cảnh báo 1 lần khi chạm `80%`, tự chuyển chế độ tiết kiệm ở `85%` (chặn cảnh báo thường, chỉ gửi `critical` và x2 cooldown), kèm lịch trình qua đêm (`22:00–06:00`) và lệnh `/arm`, `/arm auto`, `/disarm`.
* **Home Assistant Entities & Blueprint**:
  * `switch.<ten>_alerts`: Công tắc bật/tắt nhanh cảnh báo nhóm ngay trên Dashboard.
  * `sensor.<ten>_monthly_sent`: Theo dõi số tin nhắn/ảnh/file đã gửi trong tháng (lưu bền vững qua HA `Store`).
  * `blueprints/automation/zalo_bot/motion_camera_alert.yaml`: Tạo automation cảnh báo camera chỉ bằng vài cú click.

---

## Chế độ 1: Standalone Python / Docker Service

### 1.1. Lấy `chat_id` của nhóm

```bash
python3 -m zalo_camera_bot --detect-chat-id --token "123456789:your_secret_key"
```

Sau đó vào nhóm Zalo gõ `@Bot Camera xin chào` hoặc Reply tin nhắn của bot.

### 1.2. Cấu hình & chạy bằng Docker Compose

```bash
cp .env.example .env
cp config.example.yaml config.yaml
# Điền token, chat_id, camera (và GEMINI_API_KEY nếu bật AI Vision)
docker compose up -d --build
```

Thư mục `./data` được mount vào `/app/data` để giữ lại thống kê quota & trạng thái `/arm`/`/disarm` khi khởi động lại container.

### 1.3. Các lệnh tương tác trong Nhóm Zalo

Trong nhóm gõ `@Bot Camera <lệnh>` hoặc Reply tin nhắn của Bot:

- `/help` — Xem hướng dẫn sử dụng
- `/cams` (hoặc `/list`) — Liệt kê camera đang bật kèm trạng thái online/offline
- `/cam <tên>` hoặc `/snap <tên>` (hoặc `/cong`, `/cam1`) — Chụp nhanh 1 camera
- `/all` — Gửi **1 ảnh lưới** tất cả camera; `/all full` — gửi ảnh lẻ độ phân giải gốc
- `/hoi <camera> <câu hỏi>` (hoặc `/ask`) — Hỏi AI Vision về ảnh camera
- `/clip <tên> [giây]` — Quay đoạn clip MP4 ngắn từ camera RTSP và gửi qua `sendFile`
- `/arm` / `/arm auto` / `/disarm` — Bật/theo lịch trình/tắt cảnh báo an ninh (admin)
- `/mute [phút]` / `/unmute` — Tạm tắt hoặc bật lại cảnh báo trong nhóm (admin)
- `/status` — Xem trạng thái bot, lịch trình, AI Vision, sức khỏe camera & quota tháng
- `/id` — Xem Chat ID nhóm & User ID

### 1.4. Gửi cảnh báo qua HTTP API

- **`POST /api/alert`** (JSON hoặc `multipart/form-data`, hỗ trợ `boxes` vẽ khung đối tượng):
  ```bash
  curl -X POST http://localhost:8080/api/alert \
    -H "Content-Type: application/json" \
    -H "X-Alert-Token: change_me_alert_secret" \
    -d '{
      "camera": "cong_truoc",
      "title": "🚨 Phát hiện người ở cổng",
      "message": "Cảm biến chuyển động kích hoạt!",
      "level": "critical",
      "boxes": [{"box": [0.2, 0.3, 0.85, 0.65], "label": "person 94%"}],
      "include_snapshot": true
    }'
  ```
- **`POST /api/frigate`**: Nhận trực tiếp payload Frigate (`new` gửi snapshot, `end` gửi clip MP4).
- **`POST /zalo/webhook`**: Nhận sự kiện từ Zalo Bot Platform (xác thực `X-Bot-Api-Secret-Token`).
- **`GET /health`**: Trả về trạng thái bot, sức khỏe camera và thống kê quota tháng.

---

## Chế độ 2: Home Assistant Custom Component (HACS)

Thư mục `custom_components/zalo_bot/` hoàn toàn độc lập (`requirements: []`, import `Pillow` lazy khi ghép ảnh lưới), tương thích cài đặt trực tiếp qua **HACS**.

### Ví dụ Automation YAML

**1. Ghép ảnh lưới nhiều camera (`zalo_bot.send_camera_collage`):**
```yaml
action: zalo_bot.send_camera_collage
data:
  entity_ids:
    - camera.cong_truoc
    - camera.san_sau
    - camera.nha_xe
  caption: "📸 Tuần tra tổng quan định kỳ"
```

**2. Hỏi AI Vision về ảnh camera (`zalo_bot.ask_camera`):**
```yaml
action: zalo_bot.ask_camera
data:
  entity_id: camera.cong_truoc
  question: "Có bưu phẩm hoặc người lạ trước cổng không?"
```

**3. Dùng Blueprint có sẵn:**
Copy [motion_camera_alert.yaml](blueprints/automation/zalo_bot/motion_camera_alert.yaml) vào `/config/blueprints/automation/zalo_bot/` rồi tạo Automation từ giao diện Home Assistant.

---

## Kiểm thử & Phát triển

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v
```
