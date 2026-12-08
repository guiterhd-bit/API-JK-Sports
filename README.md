# Sport API — Sports M3U + XMLTV EPG

Dự án tự động lấy lịch thi đấu và các luồng phát từ nhiều API nhà đài, sau đó tổng hợp vào **một playlist duy nhất `thethao.m3u`**. Playlist, mã nguồn và workflow cập nhật đều nằm trong cùng repository GitHub.

## Cấu trúc dự án

```text
sport-api/
├── .github/
│   └── workflows/
│       └── update-sports.yml
├── scripts/
│   └── update.py
├── config.json
├── thethao.m3u          # Playlist tổng các trận trực tiếp
├── thethao-luongson.m3u # Playlist riêng Lương Sơn TV
├── highlight.m3u        # Danh mục video Highlight độc lập
├── epg.xml              # Dữ liệu XMLTV
├── referer_cache.json   # Cache Referer tự dò theo hostname
└── logos/               # Logo tĩnh (nếu dự án cần dùng)
```

Không cần repository thứ hai, token truy cập repository khác hoặc `sources.json` trung gian. Playlist riêng chỉ được tạo cho nguồn có khai báo `playlist_file` trong cấu hình.

## Playlist đầu ra

- `thethao.m3u`: chứa các luồng trận đấu trực tiếp được tổng hợp từ các API nhà đài.
- `thethao-luongson.m3u`: playlist riêng của Lương Sơn TV, chỉ được cập nhật khi API Lương Sơn tải thành công.
- `highlight.m3u`: danh mục video Highlight riêng từ Lương Sơn TV, có metadata đội bóng, giải đấu, thumbnail và thời gian. File này không được gộp vào `thethao.m3u` hoặc `epg.xml`.
- `epg.xml`: dữ liệu XMLTV, gồm kênh và lịch chương trình/trận đấu.
- `referer_cache.json`: lưu kết quả tự dò Referer theo hostname.

Khi một API lỗi tạm thời, chương trình đọc `thethao.m3u` hiện có và giữ lại các mục cũ thuộc đúng nhà đài đó (dựa trên thuộc tính `x-source`). Không cần tạo playlist tạm cho từng nhà đài. Nếu tất cả API lỗi hoặc không có luồng hợp lệ, file playlist hiện tại được giữ nguyên.

## Cấu hình API

Chỉnh danh sách API trong `config.json`:

- `id`: mã nhà đài ổn định.
- `name` / `display_name`: tên nhà đài.
- `url`, `method`, `headers`, `params`, `body`: thông tin gọi API.
- `parser`: parser riêng nếu API có cấu trúc đặc biệt.
- `enabled`: bật/tắt API.
- `stream_referer`, `stream_header_rules`: cấu hình Referer cho luồng khi cần.

Các API được tổng hợp vào cùng `thethao.m3u`. Không khai báo `playlist_file` vì dự án không xuất playlist riêng.

## M3U và EPG

Playlist giữ URL phát, tên trận, thời gian Việt Nam, tỉ số (nếu API có), `tvg-logo`, `group-title`, `tvg-id` và metadata phục vụ ứng dụng như nhà đài, môn thể thao, logo đội nhà/đội khách.

- `group-title` dùng để nhóm các luồng theo nhà đài.
- `x-source` nhận diện nhà đài của từng mục, phục vụ lọc và khôi phục dữ liệu cũ khi API lỗi.
- `x-sport` nhận diện môn thể thao khi dữ liệu nguồn hỗ trợ.
- `x-home-logo`, `x-away-logo`, `x-home-name`, `x-away-name`, `x-league` cung cấp thông tin đội và giải đấu.
- URL M3U8 được giữ nguyên. Referer của luồng được xuất theo định dạng `#EXTVLCOPT:http-referrer=...`; khả năng hỗ trợ tùy trình phát.

Thời gian EPG được chuyển về múi giờ Việt Nam. Chỉ ghi thời gian kết thúc nếu API thực sự cung cấp; chương trình không tự đoán thời lượng.

## Chạy thử trên máy tính

Yêu cầu Python 3.10+:

```bash
python -m pip install certifi
python scripts/update.py
```

Khi chạy thành công, `thethao.m3u` và `epg.xml` được tạo/cập nhật ngay trong thư mục dự án.

## Thiết lập trên tài khoản GitHub mới

1. Tạo một repository mới trên tài khoản GitHub của bạn, ví dụ `sport-api`.
2. Đưa toàn bộ nội dung trong thư mục dự án này lên repository mới (các file và thư mục nằm trực tiếp ở thư mục gốc repository).
3. Mở **Settings → Actions → General → Workflow permissions**, bật **Read and write permissions**.
4. Mở tab **Actions**, chọn workflow **Update Sports M3U + XMLTV EPG**, nhấn **Run workflow** để chạy lần đầu.
5. Sau khi chạy thành công, kiểm tra repository có `thethao.m3u` và `epg.xml`.

GitHub Actions sẽ tự chạy theo lịch 2 giờ/lần và cũng chạy khi bạn thay đổi `config.json`, `scripts/` hoặc workflow. Workflow chỉ commit các file đầu ra vào chính repository này.

## URL sử dụng trong ứng dụng

Thay `USERNAME` bằng tên tài khoản GitHub mới và `REPOSITORY` bằng tên repository:

```text
https://raw.githubusercontent.com/USERNAME/REPOSITORY/main/thethao.m3u
https://raw.githubusercontent.com/USERNAME/REPOSITORY/main/highlight.m3u
https://raw.githubusercontent.com/USERNAME/REPOSITORY/main/epg.xml
```

Nếu repository đặt Private, ứng dụng bên ngoài không thể tải các URL Raw này nếu không có cơ chế xác thực phù hợp. Nếu ứng dụng cần đọc playlist trực tiếp bằng URL Raw, hãy đặt repository ở chế độ Public.

## Lưu ý

Chỉ cấu hình các API và luồng mà bạn có quyền truy cập, sử dụng và phân phối. HTTP 403 không được tự động vượt qua; cần quyền truy cập hợp lệ từ nhà cung cấp.
