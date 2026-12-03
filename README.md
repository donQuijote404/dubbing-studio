# Dubbing Studio

Công cụ desktop **dịch, phụ đề và lồng tiếng video** (ví dụ phim ngắn tiếng Trung → tiếng Việt) bằng Gemini, chạy trên **Windows** và macOS.

App làm được:
- Nghe lời thoại (hoặc đọc phụ đề cứng trên hình) và dịch có ngữ cảnh: tên riêng, thuật ngữ, xưng hô.
- Làm mờ phụ đề cũ / logo, chèn phụ đề mới (nền đen chữ trắng, hoặc song ngữ giữ phụ đề cũ).
- Lồng tiếng bằng Gemini, Edge, hoặc VieNeu chạy trên máy (giọng tự nhiên / **clone giọng gốc nhân vật**).
- Khớp giọng lồng với khẩu hình, giữ tiếng gốc nhỏ phía sau.

---

## 1. Cài đặt và chạy

### Windows (khuyến nghị)
1. Cài **Python 3.11** (3.10–3.12 đều được) từ <https://www.python.org/downloads/>. Khi cài nhớ tick **"Add Python to PATH"**.
2. Cài **ffmpeg**: chọn một trong hai cách
   - Thêm ffmpeg vào PATH, **hoặc**
   - Tải bản dựng sẵn (ví dụ từ <https://www.gyan.dev/ffmpeg/builds/>), chép `ffmpeg.exe` và `ffprobe.exe` vào **cùng thư mục** với `run_app.bat`.
3. Bấm đúp **`run_app.bat`**. Lần đầu nó tự tạo môi trường `.venv` và cài thư viện (vài phút), những lần sau mở ngay.

### macOS
- Bấm đúp **`run_app_mac.command`** (hoặc chạy trong Terminal).
- Cần một Python **có tkinter**. Mặc định script dùng Python của `uv` (`~/.local/share/uv/python/cpython-3.10...`); dùng Python khác thì đặt biến `PYTHON=/đường/dẫn/python3`.
- Không cần cài ffmpeg riêng: nếu máy chưa có, script dùng ffmpeg đi kèm gói `imageio-ffmpeg`.

### Gemini API key
- Lấy key tại <https://aistudio.google.com/apikey>, dán vào tab **API**.
- Key được lưu trong `config.json` cạnh app. **Đừng chia sẻ hay đưa file này lên mạng** (đã có sẵn trong `.gitignore`).
- Có thể đặt biến môi trường `GEMINI_API_KEY` thay vì nhập tay.

---

## 2. Dùng nhanh trong 5 bước

1. **📁 Chọn video...** (góc trên bên phải).
2. **Đặt vùng phụ đề** trên khung xem trước:
   - Chọn "Vùng phụ đề mới" rồi kéo chuột quanh phụ đề cũ, hoặc bấm **✨ Tự dò vùng phụ đề**.
   - Logo / watermark: chọn "Vùng che thêm" rồi kéo chuột quanh nó.
3. Chọn ngôn ngữ ở tab **Dịch**, bấm **① Phân tích & Dịch**.
4. **Kiểm tra bảng câu** (tab "Danh sách câu" bên dưới), sửa nếu cần:
   - **Lời thoại**: giọng đọc đúng câu này và phụ đề hiện đúng câu này. Tag `<sigh>`… chỉ ảnh hưởng giọng đọc, không hiện trên phụ đề.
   - **Cách đọc**: cảm xúc tiếng Anh ngắn, ví dụ `angry tone`, `whispers`.
5. Chọn bộ đọc giọng ở tab **Giọng đọc**, bấm **② Lồng tiếng & Xuất video**. Xong thì bấm **📂 Mở file đã xuất**.

**Kết quả** nằm cạnh video gốc:
- `<tên>_dub_<mã ngôn ngữ>.mp4`: video đã lồng tiếng và chèn phụ đề.
- `<tên>_dub_<mã ngôn ngữ>.srt`: phụ đề rời.
- `<tên>_dub_work/`: thư mục làm việc và cache (xem mục 8).

---

## 3. Tab Dịch

| Mục | Ý nghĩa |
|---|---|
| Ngôn ngữ gốc / Dịch sang | Để "Tự nhận diện" nếu không chắc. |
| Lấy lời thoại từ | **Nghe giọng nói** khi video có người nói; **Đọc sub cứng trên hình** khi video chỉ có chữ in sẵn. |
| Thể loại | "Tự động" hoặc chọn tay (tiên hiệp, hiện đại…) để chọn văn phong và xưng hô. |
| Dịch kỹ | Thêm một lượt rà soát từng câu so với bản gốc. Chính xác hơn, tốn thêm lượt gọi. |
| Rút gọn câu quá dài | Mặc định **tắt**: giữ đủ nghĩa. Bật thì câu quá dài bị viết ngắn lại (cả lời thoại lẫn phụ đề). |
| Bối cảnh · tên nhân vật · thuật ngữ | Mỗi dòng một mục, ví dụ `苏凌 = Tô Lăng, nam chính, xưng 'ta' gọi 'ngươi'`. App luôn ưu tiên thông tin bạn ghi ở đây. |

Bước ① chạy theo thứ tự:
1. Nghe lời thoại (Gemini).
2. Căn mốc câu theo giọng nói thật.
3. Phân tích truyện: nhân vật, xưng hô, bảng thuật ngữ.
4. Dịch: mỗi câu kèm thông tin ai đang nói, xưng hô thế nào.
5. Rà soát.
6. (Tuỳ chọn, mặc định tắt) Rút gọn câu quá dài. Mặc định giữ bản dịch đủ nghĩa: giọng đọc nói đúng câu phụ đề, câu dài được đọc nhanh hơn cho kịp.
7. Đặt cách đọc cho từng câu.

---

## 4. Tab Giọng đọc

### Bộ đọc giọng

| Bộ đọc | Ưu điểm | Nhược điểm | Cần mạng / key |
|---|---|---|---|
| **Chỉ Gemini** | Tự nhiên, có cảm xúc, hiểu tag `<sigh>`, `<laugh>`… | Tốn hạn mức API | Có |
| **Chỉ Edge (miễn phí)** | Miễn phí | Microsoft hay chặn bớt khi gọi nhiều nên có thể rất chậm. Mỗi ngôn ngữ chỉ 1 giọng nam + 1 giọng nữ (đổi cao độ để khác nhau). | Mạng |
| **Gemini, hết hạn mức thì dùng Edge** | Dùng Gemini, câu nào hết hạn mức thì đọc bằng Edge | | Có |
| **Giọng tự nhiên / clone giọng gốc (VieNeu)** | 16 giọng Việt tự nhiên (Bắc/Trung/Nam), **🎭 clone giọng gốc** từng nhân vật, khoảng 1 giây mỗi câu trên CPU, không phụ thuộc mạng | Lần đầu tự cài vài trăm MB và tải model khoảng 600 MB. Không đổi giọng theo cảm xúc. Chỉ đọc tiếng Việt / tiếng Anh. | Không (trừ lần đầu tải) |

**Gợi ý chọn bộ đọc:**
- Cần ổn định, không lo mạng hay hạn mức: **VieNeu** (giọng mẫu).
- Muốn giống giọng nhân vật gốc: **VieNeu + 🎭 Clone**.
- Muốn giọng có cảm xúc nhất: **Gemini** (model `gemini-3.8-flash-tts` hoặc `gemini-3.8-flash-lite-tts`).

### Cách chia giọng
- **Một giọng cho tất cả**: hợp với thuyết minh, review.
- **Mỗi nhân vật một giọng**:
  - Sau bước ①, mỗi nhân vật (S1, S2…) hiện kèm số câu và một câu mẫu. Đổi giọng từng người, bấm ▶ để nghe chính câu của họ.
  - Với VieNeu: bấm **🎭 Clone giọng gốc cho tất cả nhân vật**, app tự cắt 5–8 giây giọng của mỗi nhân vật trong video làm mẫu.

### Phong cách đọc
- **Diễn cảm theo ngữ cảnh**: ở bước ①, Gemini đặt cách đọc cho từng câu và chèn tag âm thanh như `<sigh>`, `<laugh>`, `<gasp>`, `<short pause>`.
  - Tag **không hiện trên phụ đề**.
  - Gemini 3.8 TTS hiểu trực tiếp.
  - Edge mô phỏng bằng tốc độ, âm lượng, cao độ. VieNeu đọc theo giọng mẫu. `<short pause>` / `<long pause>` thành khoảng lặng thật.
- **Phong cách chung**: một cụm tiếng Anh ngắn áp dụng cho mọi câu, ví dụ `calm storytelling`. Theo hướng dẫn của Google, nên để trống trừ khi cần chỉnh.
- **Câu dài so với khung thời gian → đọc nhanh hơn**: tự thêm `speaking rapidly`, nghe tự nhiên hơn tua nhanh âm thanh.

### Âm thanh
| Mục | Ý nghĩa |
|---|---|
| Tiếng gốc lúc đang lồng tiếng | Mặc định 30%: vẫn nghe giọng gốc nhân vật nhỏ phía sau. |
| Tiếng gốc lúc không có lời lồng | Mặc định 100%: nhạc, hiệu ứng, câu không dịch giữ nguyên. |
| Dời giọng lồng | Giọng vào **sớm** hơn khẩu hình thì kéo sang **+**; vào muộn thì kéo sang −. |
| Tăng tốc giọng tối đa | Câu dịch dài hơn khung thời gian được đọc nhanh hơn, tối đa mức này. Vẫn không kịp thì dùng thêm khoảng lặng trước câu sau và nhanh thêm tối đa 20%; vẫn không kịp nữa mới cắt đuôi (có báo trong Nhật ký). |

App tự giảm và tăng tiếng gốc mượt quanh từng câu lồng. Khi tắt lồng tiếng, cả video dùng mức "lúc không có lời lồng".

---

## 5. Tab Phụ đề

- **Kiểu**: **Nền đen** (chữ trắng trên hộp đen ôm vừa chữ, chỉnh được độ đậm) hoặc **Viền chữ**.
- **Viền khung nền**: độ dày 0–6 px (0 = tắt), màu viền Trắng / Vàng / Xám hoặc tự nhập.
- **Thời gian hiện**: khi có lồng tiếng, phụ đề hiện lúc giọng lồng bắt đầu và **ẩn ngay khi giọng đọc xong câu đó**; không lồng tiếng thì theo thời gian câu gốc.
- **Cỡ chữ** tính theo % chiều cao video. Câu dài tự co chữ cho vừa một dòng.
- **Font**, **Màu chữ**.
- **Song ngữ (giữ phụ đề cũ)**:
  - Phụ đề cũ trên video **được giữ nguyên**, không làm mờ, không phủ tối.
  - Phụ đề dịch đặt **ngay phía trên** phụ đề cũ.
  - Khung cam lúc này là **vị trí phụ đề cũ**, nên vẽ ôm sát.
  - Vùng che thêm (đỏ) vẫn được làm mờ.
- Phụ đề luôn **đúng chữ giọng đọc nói** (cột "Lời thoại" trong bảng câu).
- **Che chữ cũ**: chỉnh độ mờ và mức phủ tối vùng phụ đề, khi không dùng song ngữ.

Khung xem trước hiển thị gần đúng kết quả: làm mờ, phụ đề mới, câu đang nói ở thời điểm đang xem. Bỏ tick "Hiện kết quả" để xem khung hình gốc khi vẽ vùng.

---

## 6. Tab API

- **API key**.
- **Model ASR/dịch**: có thể ghi nhiều model cách nhau dấu phẩy, ví dụ `gemini-3.5-flash-lite, gemini-3.5-flash`. Model đầu quá tải (503) hoặc hết hạn mức thì app tự chuyển sang model sau.
- **Model TTS / TTS dự phòng**: chỉ dùng khi bộ đọc là Gemini.

---

## 7. Tăng tốc

- Dùng **VieNeu**: bước đọc giọng không phụ thuộc Microsoft / hạn mức (sau lần đầu tải model).
- Thêm **model dự phòng** ở tab API để khỏi chờ khi Gemini quá tải.
- **Chạy lại bước ① gần như tức thì** nhờ cache (xem mục 8). Chạy lại bước ② chỉ đọc lại những câu đã sửa.
- Video dài: app tự nghe song song tối đa 3 đoạn 8 phút; rà soát và đặt cách đọc cũng chạy song song.

---

## 8. Thư mục làm việc và cache (`<tên video>_dub_work/`)

| File | Nội dung |
|---|---|
| `asr_*.json` | Kết quả nghe lời thoại. Xoá để nghe lại từ đầu. |
| `story_*.json`, `tr2_*.json`, `rv_*.json`, `dir_*.json` | Phân tích truyện, bản dịch, rà soát, cách đọc (tự dùng lại). |
| `tts_cache/` | Âm thanh từng câu đã đọc. Sửa câu nào thì chỉ câu đó được đọc lại. |
| `ref_S1.wav`… | Giọng mẫu cắt từ video để clone (VieNeu). |
| `voices.json` | Giọng đã chọn cho từng nhân vật. |
| `dub.wav`, `subs.ass` | Âm thanh lồng tiếng và phụ đề dùng để xuất video. |

Model giọng **VieNeu** lưu ở cache của HuggingFace (`~/.cache/huggingface`, trên Windows là `%USERPROFILE%\.cache\huggingface`).

---

## 9. Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| "⚠ Lỗi kết nối" khi dịch | App đã tự thử lại khoảng 4 phút với kết nối mới. Kiểm tra mạng rồi bấm lại ①; phần đã xong được giữ, app chỉ làm tiếp phần thiếu. |
| Gemini báo 503 / quá tải | Thêm model dự phòng ở tab API (mục 6). |
| Edge rất chậm, báo "closed the connection before sending any audio" | Microsoft đang chặn bớt. Chuyển sang **VieNeu** hoặc **Gemini**. |
| Video xuất ra bị câm | Xem tab Giọng đọc → Âm thanh: "Tiếng gốc lúc không có lời lồng" phải > 0 khi tắt lồng tiếng. |
| Giọng lồng lệch khẩu hình | Chỉnh **Dời giọng lồng**. Mốc câu đã tự căn theo lúc giọng thật cất lên. |
| Xưng hô sai (ví dụ mẹ lại xưng "con") | Ghi rõ vào ô Bối cảnh, ví dụ `S1 là mẹ, xưng mẹ gọi con`, rồi chạy lại ①; hoặc sửa tay ở bảng câu. |
| Câu bị cắt đuôi khi lồng | Rút gọn câu ở cột "Lời thoại" rồi chạy lại ②, hoặc tăng "Tăng tốc giọng tối đa". |
| "Không đọc được video (đã cài ffmpeg/ffprobe chưa?)" | Windows: kiểm tra ffmpeg trong PATH hoặc `ffmpeg.exe` / `ffprobe.exe` cạnh `run_app.bat`. |
| VieNeu lần đầu rất lâu | Bình thường: đang cài thư viện và tải model khoảng 600 MB. Xem tiến trình ở tab Nhật ký. |
| VieNeu: "chỉ đọc tiếng Việt/tiếng Anh" | Ngôn ngữ đích khác thì dùng Edge hoặc Gemini. |

---

## 10. Mã nguồn

| File | Vai trò |
|---|---|
| `dubbing_app.py` | Giao diện (customtkinter): cài đặt, xem trước, bảng câu, điều phối các bước. |
| `dubbing_core.py` | Xử lý: Gemini (nghe, dịch, TTS), Edge / VieNeu, căn thời gian, trộn âm, phụ đề ASS, xuất video bằng ffmpeg. |
| `run_app.bat` / `run_app_mac.command` | Chạy app trên Windows / macOS (tự tạo môi trường, cài thư viện). |
| `requirements.txt` | Thư viện cần thiết. `vieneu` không có trong danh sách vì nặng; app tự cài khi bạn chọn VieNeu lần đầu. |

---

## 11. Lưu ý

- Video, âm thanh và lời thoại được gửi lên **Google Gemini** để nghe và dịch. Khi dùng Edge, câu thoại được gửi tới Microsoft. VieNeu đọc giọng hoàn toàn trên máy.
- **Clone giọng**: chỉ dùng khi bạn có quyền với giọng nói / nội dung gốc.
- Giấy phép: VieNeu-TTS dùng Apache-2.0. Kiểm tra giấy phép các thư viện trước khi dùng thương mại.
