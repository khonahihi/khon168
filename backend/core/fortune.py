"""Tiện ích Bói Toán (miễn phí, cục bộ) và Giải Bài Tập (AI Gemini) cho KHON168.

- ``fx_boi_toan`` / ``fx_boi_tinh_duyen`` / ``fx_boi_tai_loc`` / ``fx_boi_hoc_hanh``:
  Vẽ thẻ quẻ bói ngẫu nhiên trực tiếp lên ảnh bằng Pillow, không tốn API key AI.
- ``ai_giai_bai``:
  Gửi ảnh bài tập tới Gemini text/vision model để đọc đề và vẽ lời giải ngắn gọn
  lên thẻ dán trên ảnh; nếu không thấy đề bài sẽ ghi rõ thay vì bịa đáp án.
"""
from __future__ import annotations

import base64
import io
import json
import os
import secrets
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

MAX_SIDE = 1440
HOMEWORK_ID = "ai_giai_bai"

FORTUNE_PRESETS: dict[str, str] = {
    "fx_boi_toan": "Quẻ Bói Hôm Nay",
    "fx_boi_tinh_duyen": "Quẻ Tình Duyên",
    "fx_boi_tai_loc": "Quẻ Tài Lộc",
    "fx_boi_hoc_hanh": "Quẻ Học Hành & Thi Cử",
    "fx_boi_tarot": "Lá Bài Tarot Của Bạn",
    "fx_boi_cung": "Cung Hoàng Đạo May Mắn",
    "fx_boi_an_gi": "Hôm Nay Ăn Gì?",
    "fx_boi_kiep_truoc": "Kiếp Trước Bạn Là...",
    "fx_boi_crush": "Crush Nghĩ Gì Về Bạn?",
    "fx_boi_nen_ky": "Nay Nên Hay Kỵ?",
    "fx_boi_so_may_man": "Số May Mắn Hôm Nay Là?",
}

_FORTUNES: dict[str, list[tuple[str, str]]] = {
    "fx_boi_tinh_duyen": [
        ("ĐÀO HOA NỞ RỘ", "Hôm nay có tín hiệu bật đèn xanh từ người bạn để ý. Cứ chủ động nhắn một câu nhé!"),
        ("BÌNH YÊN ĐÁNG GIÁ", "Tình cảm hiện tại cần thêm một chút lắng nghe. Đừng suy diễn quá nhiều."),
        ("DUYÊN TỚI BẤT NGỜ", "Có thể gặp lại người quen cũ hoặc nhận được lời khen bất ngờ trong ngày."),
        ("TỰ YÊU BẢN THÂN", "Khoan vội tìm ai, hôm nay năng lượng đẹp nhất thuộc về chính bạn."),
        ("NHỚ NHỚ", "Ai đó vừa nghĩ tới bạn xong đó. Độ hợp nhau hôm nay: 88%."),
        ("BẬT ĐÈN XANH", "Đối phương đang chờ bạn mở lời trước, đừng ngại thả một chiếc icon nhé!"),
        ("HẾT SUY ĐI", "Người ta chỉ rep chậm chứ không có hết thương. Bớt overthinking lại nha."),
        ("GREEN FLAG 100%", "Vũ trụ chấm điểm người bên cạnh bạn hôm nay cực uy tín, cứ tin tưởng đi."),
        ("CHỜ TIN NHẮN", "Điện thoại sắp rung lên với một chiếc tin nhắn khiến bạn cười tủm tỉm cả buổi."),
        ("VIBE HỢP GU", "Hôm nay dễ gặp người nói chuyện hợp tần số tới mức quên luôn giờ đi ngủ."),
        ("ĐỘ HỢP: 36%", "Khoan vội rung động, ưu tiên đi uống trà sữa yêu bản thân trước đã!"),
        ("CRUSH ĐANG XEM", "Đăng tấm này lên Locket là đúng bài — có người đang lướt xem story của bạn đấy."),
        ("TÍN HIỆU MẬP MỜ", "Nên hỏi thẳng hay giữ im lặng? Vũ trụ khuyên bạn cứ chill, đừng tự làm khổ mình."),
        ("CƠM CHÓ NGẬP TRÀN", "Hôm nay ra đường cẩn thận kẻo va phải cặp đôi phát cẩu lương miễn phí."),
        ("HẾT DUYÊN RỒI", "Nếu người ta muốn ở lại thì đã không để bạn phải đoán. Buông tay nhẹ cho đỡ mệt."),
        ("CHỜ NGƯỜI KHÔNG TỚI", "Đừng đứng mãi ở ga tàu không có chuyến, bạn xứng đáng được ai đó chọn làm ưu tiên."),
        ("ĐANG CHỮA LÀNH", "Hôm nay hơi chạnh lòng chút thôi, khóc xong rồi lau nước mắt đi uống trà sữa nha."),
        ("BLOCK CHO NHẸ ĐẦU", "Thấy nick người cũ hiện lên mà tim vẫn nhói thì ẩn luôn cho bình yên."),
        ("ĐỘC THÂN VUI TÍNH", "Không có người yêu thì không phải dỗ ai, tối ngủ một mạch tới sáng quá sướng!"),
        ("MẮT CAY CAY", "Nghe trúng bài nhạc suy lúc 11 giờ đêm là tự nhiên thấy nhớ một người từng thương."),
        ("SITUATIONS-HIP", "Trên tình bạn dưới tình yêu, cứ mập mờ thế này là dễ tốn nước mắt lắm đấy."),
        ("RED FLAG DI ĐỘNG", "Nghe lời đường mật thì sướng tai thật, nhưng nhìn cách họ đối xử rồi hẵng tin."),
        ("NGƯỜI MỚI ĐANG TỚI", "Đừng đóng cửa trái tim vì chuyện cũ, có một người tử tế sắp bước vào rồi."),
        ("TIN NHẮN NỬA ĐÊM", "Ai đó chuẩn bị nhắn 'ngủ chưa' — trả lời hay đi ngủ luôn là tùy bạn đó!"),
        ("THÍCH THẦM LÂU RỒI", "Có người giữ ảnh của bạn trong máy hoặc lén xem trang cá nhân mỗi tối."),
        ("YÊU ĐÚNG NGƯỜI", "Ở cạnh đúng người thì bạn chẳng cần phải gồng, chỉ việc làm em bé thôi."),
        ("GHÉT CẢ THẾ GIỚI", "Hôm nay ai cũng có đôi, riêng mình thì ôm điện thoại cày phim tới sáng."),
        ("HẾT LỤY RỒI NHA", "Sáng nay thức dậy tự nhiên thấy hết thương người cũ — chúc mừng bạn tốt nghiệp!"),
        ("TÊN CÓ CHỮ H?", "Người yêu tương lai đang ở rất gần, có thể là người hay trêu bạn mỗi ngày."),
        ("ĐỘ HỢP: 96%", "Hai đứa nói chuyện hợp rơ tới mức bạn bè xung quanh nhìn cũng thấy mùi cơm chó."),
        ("LỜI HỨA GIÓ BAY", "Người ta chỉ hứa lúc vui thôi, đừng giữ mãi một câu nói làm nặng lòng mình."),
        ("CHỐT KÈO HẸN HÒ", "Cuối tuần này dễ có buổi đi chơi riêng siêu lãng mạn, nhớ chuẩn bị đồ xinh nha!"),
    ],
    "fx_boi_tai_loc": [
        ("LỘC NHỎ GÕ CỬA", "Có khoản thu bất ngờ hoặc được mời ăn uống miễn phí. Giữ tâm thế vui vẻ nhé!"),
        ("GIỮ CHẶT HẦU BAO", "Cẩn thận chốt đơn lúc khuya! Hôm nay hợp tiết kiệm hơn là chi tiêu mạnh."),
        ("QUÝ NHÂN PHÙ TRỢ", "Việc tưởng bế tắc sẽ có người gợi ý đúng hướng giúp bạn tiết kiệm công sức."),
        ("THUẬN BUỒM XUÔI GIÓ", "Kế hoạch đang đi đúng quỹ đạo, cứ kiên trì thêm một nhịp sẽ thấy kết quả."),
        ("TÀI LỘC 45%", "Ví đang hơi gầy, hạn chế lướt sàn cam với chốt đơn cảm tính hôm nay nha."),
        ("TIỀN VÀO NHƯ NƯỚC", "Một cơ hội nhỏ hôm nay có thể mang lại khoản thưởng xứng đáng cuối tuần."),
        ("CHÁY VÍ CẢNH BÁO", "Hôm nay không mua trà sữa là bạn đã tự cứu mình khỏi cảnh cuối tháng ăn mì."),
        ("CÓ NGƯỜI KHAO", "Tín hiệu vũ trụ báo sắp được bạn thân hoặc người quen rủ đi ăn miễn phí!"),
        ("LƯƠNG VỀ CHƯA?", "Kiểm tra số dư thấy hơi trầm cảm nhẹ, nhưng yên tâm sắp có lộc bù lại."),
        ("ĐỘT BIẾN SỐ DƯ", "Cơ hội kiếm thêm thu nhập phụ đang ở ngay trước mắt, đừng lười nữa!"),
        ("NÊN - KỴ", "Nên: giữ chặt tiền mặt. Kỵ: cho bạn thân mượn tiền hứa mai trả."),
        ("VÍA THẦN TÀI", "Hôm nay đi đâu cũng gặp deal hời, mua gì cũng được giảm giá bất ngờ."),
        ("ĐẦU TƯ BẢN THÂN", "Tiêu tiền cho sức khỏe và học hành hôm nay là khoản lời nhất tuần."),
        ("TÀI CHÍNH ỔN ÁP", "Không giàu đột xuất nhưng đủ rủng rỉnh để tự thưởng một ly matcha latte."),
        ("VÍ RỖNG TUẾCH", "Tiền lương vừa về chưa kịp ấm tay đã bay theo hóa đơn và trà sữa."),
        ("THẤT TÌNH ĐỠ TỐN", "Ít ra chia tay xong không phải tốn tiền mua quà, để dành tiền đó tự nuông chiều mình!"),
        ("BUỒN VÌ HẾT TIỀN", "Tâm trạng tụt mood 50% chỉ vì mở app ngân hàng thấy số dư còn đúng 12 nghìn."),
        ("TRÚNG KÈO THƠM", "Hôm nay tinh thần phơi phới, làm việc gì cũng hanh thông và dễ chốt đơn ngon."),
    ],
    "fx_boi_hoc_hanh": [
        ("TRÍ NHỚ SIÊU PHÀM", "Hôm nay đầu óc cực sáng, học 1 hiểu 2 — tranh thủ ôn phần khó nhất đi!"),
        ("QUA MÔN NGOẠN MỤC", "Đừng bỏ cuộc phút chót, phần bạn vừa xem lại rất dễ trúng tủ đấy."),
        ("CẦN NGHỈ NGƠI NHẸ", "Não đang hơi quá tải, nghỉ 15 phút uống nước rồi quay lại sẽ hiệu quả hơn."),
        ("TẬP TRUNG CAO ĐỘ", "Tắt thông báo 45 phút là xong gọn bài tập hôm nay ngay."),
        ("CHẮC TAY 9 ĐIỂM", "Làm bài cẩn thận từng bước là ăn trọn điểm phần quen thuộc."),
        ("TRÚNG TỦ PHÚT CHÓT", "Ôn kỹ lại ghi chú ngắn trước giờ G sẽ cứu bạn một bàn thua trông thấy."),
        ("DEADLINE SÁT ĐÍT", "Đừng lướt điện thoại nữa, mở vở ra làm ngay còn kịp nộp trước 23:59!"),
        ("NÃO ĐANG LOADING", "Pin học tập còn 37%, chợp mắt 20 phút rồi chiến tiếp sẽ tỉnh táo hơn."),
        ("TÍN HIỆU QUA MÔN", "Cô giáo hôm nay dễ tính bất ngờ, chỉ cần đi học đủ là đã thắng 50%."),
        ("BUFF NHÂN PHẨM", "Khoanh bừa cũng dễ trúng đáp án đúng, nhưng học bài vẫn chắc ăn hơn nhé."),
        ("CHĂM CHỈ LEVEL MAX", "Ngồi vào bàn 30 phút thôi là vào guồng chạy mượt hơn cả máy mới."),
        ("CỨU BỒ ĐÚNG LÚC", "Sắp có đứa bạn gửi tài liệu ôn tập siêu xịn cứu nguy cho bạn."),
        ("KHÔNG RỚT ĐÂU", "Bình tĩnh đọc kỹ đề bài, kiến thức nằm sẵn trong đầu bạn cả rồi."),
        ("TOP ĐẦU LỚP", "Phong độ hôm nay cực cháy, cứ giữ nhịp này là cuối kỳ đẹp như mơ."),
        ("HỌC KHÔNG VÔ", "Nhìn trang sách mà đầu toàn nghĩ về người cũ, thôi gập vở nghỉ 10 phút cho tỉnh."),
        ("MẤT NGỦ VÌ SUY", "Thức tới 2h sáng vừa ôn bài vừa nghe nhạc buồn, sáng ra mắt như gấu trúc."),
        ("HẾT SUY RỒI HỌC", "Người yêu có thể chưa có nhưng học bổng và qua môn thì nhất định phải giành lấy!"),
        ("CHILL NHẸ QUA MÔN", "Tâm trạng hôm nay vui vẻ lạ thường, đọc bài một lượt là nhớ như in."),
    ],
    "fx_boi_toan": [
        ("ĐẠI CÁT", "Mọi việc hôm nay trôi chảy bất ngờ. Cứ mạnh dạn thử điều bạn đang phân vân."),
        ("TRUNG CÁT", "Một ngày nhẹ nhàng, không biến cố lớn. Hợp để gặp bạn bè và nạp năng lượng."),
        ("TIỂU CÁT", "Có chút thử thách nhỏ buổi đầu nhưng cuối ngày sẽ mỉm cười nhẹ nhõm."),
        ("TÍN HIỆU VŨ TRỤ", "Điều bạn mong chờ đang đến gần hơn bạn nghĩ — giữ tinh thần tích cực nhé!"),
        ("QUẺ TRUNG BÌNH", "Nhẫn một chút, trời sẽ sáng. Hôm nay hợp làm việc quen thuộc hơn là mạo hiểm."),
        ("NĂNG LƯỢNG 92%", "Tinh thần lên cao, làm gì cũng thấy gọn gàng và dễ gặp người hợp gu."),
        ("ĐEN THUI", "Ở nhà đắp chăn xem phim là thượng sách, nay ra đường dễ gặp chuyện cồng kềnh."),
        ("PIN CÒN 67%", "Hơi mệt nhẹ rồi đó, ngủ một giấc thật sâu là mai lại hồi sinh ngay."),
        ("VIBE CHILL PHẾT", "Không drama, không deadline dí — hôm nay sinh ra là để bạn tận hưởng."),
        ("BỚT NÓNG TÍNH", "Gặp chuyện tréo ngoe thì hít sâu 3 giây, cười nhẹ một cái rồi đi tiếp."),
        ("QUÝ NHÂN Ở GẦN", "Ai đó đang thầm cảm ơn hoặc sẵn sàng giúp bạn một tay khi cần."),
        ("LÀM ĐI ĐỪNG SỢ", "Nghĩ nhiều cũng không giải quyết được, thử một lần biết đâu lại thành công rực rỡ."),
        ("TRÁNH DRAMA", "Hôm nay thấy chuyện gì lạ thì lướt qua cho nhẹ đầu, đừng hóng kẻo vạ lây."),
        ("MAI TÍNH SAU", "Hôm nay cứ sống trọn vẹn cho bản thân, chuyện khó để ngày mai giải quyết."),
        ("HƠI SUY NHẸ", "Trời hôm nay hơi âm u, tâm trạng cũng chùng xuống một nhịp — ôm bản thân một cái nhé."),
        ("CHIA TAY BÌNH YÊN", "Mất một người không trân trọng mình không phải mất mát, mà là giải thoát."),
        ("CƯỜI TƯƠI LÊN NÀO", "Chuyện buồn hôm qua để lại phía sau, hôm nay bạn chỉ việc xinh đẹp và vui vẻ thôi."),
        ("MỘT MÌNH VẪN ỔN", "Đôi khi cô đơn một chút lại hay, ít nhất không ai làm tim bạn đau nữa."),
    ],
    "fx_boi_tarot": [
        ("THE WORLD", "Thế Giới: một chặng đường trọn vẹn sắp khép lại để mở ra chương mới rực rỡ."),
        ("THE LOVERS", "Tình Nhân: kết nối cảm xúc hôm nay cực mạnh, hợp để bày tỏ hoặc hẹn hò."),
        ("THE STAR", "Ngôi Sao: hy vọng và chữa lành — mọi vết xước cũ đang dần dịu lại."),
        ("THE SUN", "Mặt Trời: năng lượng tích cực ngập tràn, đi đâu cũng tỏa sáng thu hút mọi người."),
        ("THE FOOL", "Chàng Khờ: cứ mạnh dạn bước ra khỏi vùng an toàn, vũ trụ sẽ đỡ lưng cho bạn."),
        ("WHEEL OF FORTUNE", "Bánh Xe Số Phận: vận may sắp xoay chiều theo hướng có lợi bất ngờ."),
        ("THE EMPEROR", "Hoàng Đế: hôm nay bạn làm chủ cuộc chơi, quyết đoán là thắng lớn."),
        ("THE MAGICIAN", "Ảo Thuật Gia: bạn có đủ mọi thứ trong tay rồi, chỉ cần bắt tay vào làm thôi."),
        ("THE MOON", "Mặt Trăng: tâm trạng hơi mông lung và nhạy cảm, đừng suy diễn tin nhắn lúc khuya."),
        ("THE TOWER", "Tòa Tháp: một chuyện cũ sụp đổ để dọn chỗ cho điều tốt đẹp hơn bước vào."),
        ("THE HERMIT", "Ẩn Sĩ: hôm nay hợp ở một mình nghe nhạc, chữa lành sau những ngày mệt mỏi."),
        ("TEN OF SWORDS", "Mười Kiếm: đau nhất rồi cũng sẽ qua, từ ngày mai mọi thứ chỉ có đi lên thôi."),
        ("THE EMPRESS", "Nữ Hoàng: hôm nay vibe của bạn cực sang và cuốn hút, tự nhiên mọi người đều quý."),
        ("THE HIGH PRIESTESS", "Nữ Tư Tế: trực giác bật max, cảm giác đầu tiên mách bảo điều gì thì cứ tin đi."),
        ("THE CHARIOT", "Cỗ Xe: tiến thẳng về phía trước, không gì cản nổi bạn chốt xong mục tiêu hôm nay."),
        ("STRENGTH", "Sức Mạnh: dịu dàng nhưng cực kỳ bản lĩnh, chuyện khó tới đâu bạn cũng cân được."),
        ("TEMPERANCE", "Cân Bằng: bình tĩnh lại nào, chậm một nhịp để chữa lành và giữ nhịp sống chill."),
        ("DEATH", "Tái Sinh: đóng lại hẳn một mối quan hệ hay thói quen cũ để phiên bản mới tỏa sáng."),
        ("THE DEVIL", "Ác Quỷ: cảnh báo cám dỗ — coi chừng lụy người cũ hoặc chốt đơn quá tay lúc nửa đêm!"),
        ("ACE OF CUPS", "Át Cốc: tim sắp rung rinh trở lại, có một khởi đầu tình cảm cực kỳ ngọt ngào."),
        ("TEN OF CUPS", "Mười Cốc: bình yên và hạnh phúc trọn vẹn bên gia đình, bạn thân hoặc người thương."),
        ("THREE OF SWORDS", "Ba Kiếm: hơi nhói lòng một chút, cho phép bản thân buồn nốt hôm nay rồi ngày mai đứng dậy."),
        ("ACE OF PENTACLES", "Át Tiền: cơ hội tài lộc hoặc một chiếc kèo thơm bất ngờ đang gõ cửa rồi đấy!"),
        ("TWO OF CUPS", "Hai Cốc: hai tâm hồn đồng điệu, crush cũng đang có tình cảm với bạn y như bạn nghĩ."),
        ("KNIGHT OF CUPS", "Hiệp Sĩ Cốc: sắp có người chủ động thả thính hoặc rủ bạn đi hẹn hò cực lãng mạn."),
        ("PAGE OF CUPS", "Tiểu Đồng Cốc: một tin nhắn ngây ngô nhưng siêu dễ thương đang trên đường tới."),
        ("SIX OF CUPS", "Sáu Cốc: người cũ hoặc kỷ niệm xưa bỗng ùa về, cân nhắc kỹ trước khi quay lại nha."),
        ("FIVE OF CUPS", "Năm Cốc: đừng tiếc mãi chiếc cốc đã đổ, quay lưng lại là thấy người thương bạn đang chờ."),
        ("EIGHT OF CUPS", "Tám Cốc: đủ mệt rồi thì rời đi thôi, bước ra khỏi mối quan hệ làm bạn tổn thương."),
        ("FOUR OF WANDS", "Bốn Gậy: tình cảm bền chặt, ổn định và sắp có buổi hẹn kỷ niệm siêu vui."),
        ("QUEEN OF CUPS", "Nữ Hoàng Cốc: trái tim dịu dàng nhưng hãy yêu bản thân trước khi trao hết cho ai."),
        ("THE LOVERS REVERSED", "Tình Nhân Ngược: hai đứa đang lệch sóng hoặc thiếu giao tiếp, bớt im lặng lại nhé."),
    ],
    "fx_boi_cung": [
        ("NHÂN MÃ", "Cung hợp vibe nhất hôm nay! Tự do, vui vẻ và dễ gặp chuyện bất ngờ thú vị."),
        ("SƯ TỬ", "Tâm điểm của mọi ánh nhìn — hôm nay tự tin lên là auto thắng."),
        ("THIÊN BÌNH", "Cân bằng và duyên dáng, dễ làm hòa hoặc kết nối lại với người quan trọng."),
        ("BẢO BÌNH", "Ý tưởng độc lạ hôm nay cực kỳ sáng giá, đừng ngại khác biệt."),
        ("BẠCH DƯƠNG", "Năng lượng bùng nổ, làm việc gì cũng nhanh gọn dứt khoát."),
        ("SONG NGƯ", "Trực giác siêu nhạy, tin vào cảm giác đầu tiên của bạn hôm nay nhé."),
        ("KIM NGƯU", "Ổn định và hưởng thụ — hợp đi ăn ngon và chill cùng người thân."),
        ("SONG TỬ", "Nói chuyện duyên hết nấc, nhắn tin với ai cũng kéo dài tới khuya."),
        ("CỰ GIẢI", "Ấm áp và tinh tế, hôm nay dễ nhận được sự quan tâm ngọt ngào."),
        ("XỬ NỮ", "Mọi thứ đâu vào đấy, hoàn thành mục tiêu gọn gàng không tì vết."),
        ("BỌ CẠP", "Bí ẩn và cuốn hút — có người đang tò mò về bạn lắm đấy."),
        ("MA KẾT", "Kỷ luật tạo nên kết quả, cố thêm chút nữa là hái quả ngọt."),
        ("BẢO BÌNH HỆ SUY", "Ngoài mặt cười nói vui vẻ vậy chứ tối về lại bật playlist thất tình một mình."),
        ("SONG NGƯ MÍT ƯỚT", "Dễ xúc động vì một câu nói nhỏ, hôm nay cần được ôm và vỗ về nhiều hơn."),
        ("NHÂN MÃ HỆ CHILL", "Dù buồn tới đâu cũng chỉ mất nửa tiếng, sau đó lại rủ bạn đi ăn lẩu ngay."),
    ],
    "fx_boi_an_gi": [
        ("BÚN CHẢ", "Vũ trụ đã chọn rồi, xách xe đi ăn ngay cho nóng kẻo hết giờ trưa!"),
        ("TRÀ SỮA FULL TOPPING", "Tâm trạng cần được chữa lành bằng đường và trân châu đen ngay lập tức."),
        ("PHỞ BÒ TÁI LĂN", "Ấm bụng, đủ chất, ăn xong là tỉnh táo chạy deadline tới tối."),
        ("CƠM TẤM SƯỜN BÌ", "Chân ái quốc dân — không cần nghĩ nhiều, chốt đơn đĩa sườn nướng ngay."),
        ("BÚN ĐẬU MẮM TÔM", "Hôm nay hợp tụ tập bạn thân làm một mẹt đầy đủ không thiếu món nào."),
        ("MÌ CAY CẤP ĐỘ 2", "Ăn nhẹ cho tỉnh người, vừa hít hà vừa xả hết stress hôm nay."),
        ("BÁNH MÌ THẬP CẨM", "Nhanh gọn lẹ mà vẫn ngon xuất sắc, hợp ngày bận rộn."),
        ("LẨU THÁI CHUA CAY", "Tối nay rủ hội bạn đi làm nồi lẩu xì xụp là hết nước chấm!"),
        ("CHÈ SẦU RIÊNG", "Thất tình thì ăn đồ ngọt cho đời đỡ đắng, buồn gì cũng qua sau một ly chè."),
        ("KEM SÔ-CÔ-LA", "Đang tụt mood thì làm ngay một cây kem mát lạnh để reset lại tâm trạng."),
        ("CHÁO SƯỜN NÓNG", "Hôm nay hơi mệt và chênh vênh, ăn bát cháo nóng cho ấm lòng rồi ngủ sớm nhé."),
    ],
    "fx_boi_kiep_truoc": [
        ("CHÚ CHIM SẺ", "Kiếp trước bạn là chú chim sẻ hay hóng chuyện, kiếp này vẫn mê hóng drama."),
        ("HOÀNG THƯỢNG MÈO", "Kiếp trước là mèo béo được cưng chiều, kiếp này chỉ thích ngủ và ăn ngon."),
        ("PHÚ BÀ QUẬN NHẤT", "Kiếp trước tiêu tiền không cần nhìn giá, kiếp này đang chờ ngày hồi phục."),
        ("THÁM TỬ LỪNG DANH", "Kiếp trước điều tra phá án, kiếp này soi story crush không trượt phát nào."),
        ("CAPYBARA CHILL", "Kiếp trước tu tại chỗ, kiếp này gặp chuyện gì cũng bình tĩnh đến lạ."),
        ("TỔNG TÀI BÁ ĐẠO", "Kiếp trước đứng đầu tập đoàn, kiếp này vẫn thích ra lệnh cho bạn thân."),
        ("TIÊN CÁ MÊ NGỦ", "Kiếp trước lặn biển sâu, kiếp này cứ chạm gối là ngủ quên trời đất."),
        ("CHIẾN THẦN CHỐT ĐƠN", "Kiếp trước đi buôn xuyên lục địa, kiếp này 0h00 là canh sale sàn cam."),
        ("CÔNG CHÚA HAY KHÓC", "Kiếp trước mít ướt số một, kiếp này nghe bài nhạc buồn thôi cũng rơm rớm."),
        ("CHIẾN BINH THẤT TÌNH", "Kiếp trước lụy tình hết phần thiên hạ, kiếp này hứa sẽ yêu bản thân hơn."),
        ("GẤU TRÚC THỨC KHUYA", "Kiếp trước canh đêm, kiếp này 2h sáng vẫn online ngắm trần nhà."),
    ],
    "fx_boi_crush": [
        ("NHỚ NHỚ", "Vừa nghĩ tới bạn xong đó. Độ hợp nhau hôm nay: 89%."),
        ("BỊ THÍCH RỒI", "Người ta hay liếc nhìn hoặc rep bạn nhanh bất thường mà bạn không để ý thôi."),
        ("CHỜ BẠN REP", "Đang cầm điện thoại lướt qua lướt lại chỉ để đợi thông báo từ bạn."),
        ("THẤY BẠN CUTE", "Mỗi lần bạn đăng ảnh lên Locket là người ta thả tim không sót tấm nào."),
        ("MUỐN RỦ ĐI CHƠI", "Đang kiếm cớ rủ bạn đi uống nước mà chưa biết mở lời sao cho tự nhiên."),
        ("ĐANG NGẠI NGÙNG", "Ngoài mặt tỏ ra bình thường vậy thôi chứ trong lòng rung rinh rồi đó."),
        ("QUÁ HỢP GU", "Nói chuyện với bạn lúc nào cũng thấy vui hơn hẳn những người khác."),
        ("CẦN THÊM THÍNH", "Tín hiệu đã lên 70% rồi, thả thêm một chiếc caption nhẹ là dính ngay!"),
        ("CHỈ LÀ BẠN THÔI", "Hơi buồn nhẹ: người ta xem bạn là bạn thân, còn bạn lại lỡ thương nhiều hơn."),
        ("ĐÃ XEM KHÔNG REP", "Seen từ 3 tiếng trước mà chưa trả lời — thôi cất điện thoại đi ngủ cho đỡ suy."),
        ("KHÔNG CÙNG TẦN SỐ", "Đừng cố chạy theo người không ngoái lại, ngoài kia còn nhiều người tốt hơn."),
        ("CHÚC MỪNG BẠN", "Người ta cũng đang lén cười khi thấy thông báo tin nhắn từ bạn đấy!"),
        ("LỐP TRƯỞNG CHÍNH HIỆU", "Chúc mừng bạn giữ vững ngôi vương lốp dự phòng hạng A — gọi là có mặt ngay!"),
        ("CHỜ ĐẾN LƯỢT", "Đang xếp hàng chờ người ta chia tay người yêu mới hoặc chán mối kia... cố lên nha."),
        ("BẠN THÂN KHÁC GIỚI", "Nghe câu 'em chỉ xem anh như anh trai' mà tim rớt xuống tới gót chân."),
        ("TRỢ LÝ TÂM LÝ", "Buồn thì nhắn bạn nghe hết đêm, tới lúc vui lại đi chơi với người khác."),
        ("HẾT VAI THÌ CÚT", "Người ta vừa hết cô đơn xong là tin nhắn của bạn tự động trôi xuống đáy xã hội."),
        ("THOÁT KIẾP LỐP XE", "Hôm nay vũ trụ cấp visa cho bạn nghỉ làm lốp trưởng, đi tìm người biết trân trọng đi!"),
    ],
    "fx_boi_nen_ky": [
        ("NÊN - KỴ", "Nên: thử một món mới. Kỵ: nhắn tin cho người yêu cũ lúc nửa đêm."),
        ("NÊN - KỴ", "Nên: đi ngủ sớm trước 12h. Kỵ: mở app đặt đồ ăn khuya."),
        ("NÊN - KỴ", "Nên: chủ động bắt chuyện với crush. Kỵ: giữ trong lòng rồi overthinking."),
        ("NÊN - KỴ", "Nên: mặc đồ màu sáng cho lên vía. Kỵ: cho bạn thân mượn tiền không giấy."),
        ("NÊN - KỴ", "Nên: dọn lại bàn học / phòng ngủ. Kỵ: trì hoãn deadline tới phút chót."),
        ("NÊN - KỴ", "Nên: uống đủ nước và cười nhiều. Kỵ: cãi nhau với người cố chấp."),
        ("NÊN - KỴ", "Nên: chụp thật nhiều ảnh đẹp. Kỵ: xóa ảnh vì tự ti."),
        ("NÊN - KỴ", "Nên: tự thưởng một ly trà sữa. Kỵ: nhìn số dư tài khoản lúc buồn."),
        ("NÊN - KỴ", "Nên: xóa ảnh người cũ cho nhẹ máy. Kỵ: lướt lại tin nhắn cũ lúc 1 giờ sáng."),
        ("NÊN - KỴ", "Nên: đi dạo nghe nhạc chill. Kỵ: nghe nhạc thất tình rồi tự làm mình buồn thêm."),
        ("NÊN - KỴ", "Nên: ôm bạn thân kể hết nỗi lòng. Kỵ: giấu buồn một mình rồi thức trắng đêm."),
        ("NÊN - KỴ", "Nên: tắt thông báo làm việc tập trung. Kỵ: lướt TikTok '5 phút' rồi mất 3 tiếng."),
        ("NÊN - KỴ", "Nên: chốt đơn món cần thiết. Kỵ: xem livestream săn sale lúc đang đói."),
        ("NÊN - KỴ", "Nên: yêu bản thân và giữ giá. Kỵ: làm lốp trưởng miễn phí cho người vô tâm."),
        ("NÊN - KỴ", "Nên: ra ngoài hít thở nắng gió. Kỵ: nằm lì trên giường suy diễn chuyện chưa xảy ra."),
        ("NÊN - KỴ", "Nên: ăn cơm nhà tiết kiệm tiền. Kỵ: rủ bạn đi cà phê xong chụp 100 tấm không gọi nước."),
        ("NÊN - KỴ", "Nên: nói thẳng điều mình muốn. Kỵ: im lặng rồi mong người ta tự hiểu."),
        ("NÊN - KỴ", "Nên: ngủ trưa 20 phút nạp pin. Kỵ: uống 2 ly cà phê rồi mất ngủ tới sáng."),
        ("NÊN - KỴ", "Nên: lưu giữ khoảnh khắc vui trên Locket. Kỵ: đăng story ẩn ý chờ đúng 1 người xem."),
        ("NÊN - KỴ", "Nên: bỏ qua chuyện nhỏ nhặt cho nhẹ đầu. Kỵ: soi lại lỗi cũ để tự làm mình cáu."),
        ("NÊN - KỴ", "Nên: học trước mỗi ngày một chút. Kỵ: để tới đêm trước ngày thi mới cầu nguyện."),
    ],
}

_LUCKY_COLORS = ["Vàng Kim", "Xanh Mint", "Hồng Pastel", "Trắng Sữa", "Xanh Dương", "Tím Lavender"]

# Giao diện thẻ theo từng chủ đề: (top_rgb, bottom_rgb, border_rgb, header_rgb, title_rgb, body_rgb, footer_rgb)
_CARD_THEMES: dict[str, tuple[tuple[int, int, int], ...]] = {
    "fx_boi_tinh_duyen": (
        (146, 26, 82),
        (78, 12, 44),
        (253, 214, 150),
        (255, 224, 238),
        (255, 250, 232),
        (252, 231, 243),
        (253, 224, 175),
    ),
    "fx_boi_tai_loc": (
        (16, 94, 52),
        (7, 46, 25),
        (245, 196, 81),
        (209, 250, 229),
        (253, 224, 71),
        (236, 253, 245),
        (253, 224, 130),
    ),
    "fx_boi_hoc_hanh": (
        (36, 42, 122),
        (16, 20, 68),
        (245, 196, 81),
        (224, 231, 255),
        (253, 224, 71),
        (238, 242, 255),
        (218, 226, 255),
    ),
    "fx_boi_toan": (
        (98, 20, 28),
        (46, 8, 14),
        (245, 196, 81),
        (254, 226, 226),
        (253, 224, 71),
        (254, 242, 242),
        (253, 214, 150),
    ),
    "fx_boi_tarot": (
        (42, 28, 110),
        (18, 12, 58),
        (245, 196, 81),
        (224, 231, 255),
        (255, 250, 232),
        (238, 242, 255),
        (253, 224, 130),
    ),
    "fx_boi_cung": (
        (26, 48, 118),
        (12, 22, 66),
        (253, 224, 130),
        (219, 234, 254),
        (255, 255, 255),
        (239, 246, 255),
        (191, 219, 254),
    ),
    "fx_boi_an_gi": (
        (110, 26, 22),
        (54, 10, 10),
        (253, 214, 150),
        (254, 226, 226),
        (253, 224, 71),
        (255, 247, 237),
        (253, 186, 116),
    ),
    "fx_boi_kiep_truoc": (
        (52, 28, 102),
        (22, 12, 54),
        (253, 224, 130),
        (237, 233, 254),
        (255, 255, 255),
        (245, 243, 255),
        (221, 214, 254),
    ),
    "fx_boi_crush": (
        (168, 24, 88),
        (88, 10, 48),
        (253, 214, 175),
        (255, 228, 240),
        (255, 250, 235),
        (253, 242, 248),
        (251, 207, 232),
    ),
    "fx_boi_nen_ky": (
        (88, 24, 34),
        (40, 10, 16),
        (245, 196, 81),
        (254, 226, 226),
        (253, 224, 71),
        (254, 242, 242),
        (253, 214, 150),
    ),
    "fx_boi_so_may_man": (
        (6, 78, 59),
        (4, 47, 46),
        (251, 191, 36),
        (209, 250, 229),
        (253, 224, 71),
        (236, 253, 245),
        (253, 230, 138),
    ),
    "homework": (
        (250, 252, 250),
        (234, 244, 237),
        (34, 150, 86),
        (21, 128, 61),
        (22, 163, 74),
        (30, 41, 59),
        (71, 85, 105),
    ),
}


class FortuneError(Exception):
    """Lỗi khi xử lý Bói Toán hoặc Giải Bài Tập."""

    def __init__(self, code: str, message: str = "", status: int = 400):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"


def _load_font(size: int, *, style: str = "body", bold: bool | None = None) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    if bold is True and style == "body":
        style = "bold"
    if style == "display":
        names = ("Anton-Regular.ttf", "Oswald.ttf", "Roboto-Bold.ttf", "PlayfairDisplay.ttf")
    elif style == "bold":
        names = ("Oswald.ttf", "Roboto-Bold.ttf", "Anton-Regular.ttf", "Roboto-Regular.ttf")
    else:
        names = ("Oswald.ttf", "Roboto-Regular.ttf", "Roboto-Bold.ttf")

    candidates = [str(FONTS_DIR / n) for n in names] + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _prepare_canvas(image_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(image_bytes)) as im:
        if im.width * im.height > 25_000_000:
            raise FortuneError("image_too_large", "Ảnh vượt quá kích thước cho phép.", 400)
        rgb = ImageOps.exif_transpose(im).convert("RGBA")
        rgb.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        return rgb


def _vertical_gradient(width: int, height: int, top: tuple[int, int, int], bottom: tuple[int, int, int], alpha: int = 242) -> Image.Image:
    strip = Image.new("RGBA", (1, max(1, height)))
    for y in range(max(1, height)):
        t = y / max(1, height - 1)
        r = round(top[0] + (bottom[0] - top[0]) * t)
        g = round(top[1] + (bottom[1] - top[1]) * t)
        b = round(top[2] + (bottom[2] - top[2]) * t)
        strip.putpixel((0, y), (r, g, b, alpha))
    return strip.resize((max(1, width), max(1, height)))


def _wrap_by_width(draw: ImageDraw.ImageDraw, lines: list[str], font: ImageFont.ImageFont | ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    wrapped: list[str] = []
    for raw in lines:
        words = raw.strip().split()
        if not words:
            continue
        cur = words[0]
        for word in words[1:]:
            trial = f"{cur} {word}"
            if draw.textlength(trial, font=font) <= max_w:
                cur = trial
            else:
                wrapped.append(cur)
                cur = word
        wrapped.append(cur)
    return wrapped[:5]


def _draw_corner_ornament(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, color: tuple[int, int, int, int]) -> None:
    draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=color, width=max(1, r // 4))
    inner = max(2, r // 3)
    draw.ellipse([(cx - inner, cy - inner), (cx + inner, cy + inner)], fill=color)


def _draw_card(
    base: Image.Image,
    header: str,
    title: str,
    body_lines: list[str],
    footer: str,
    theme_key: str = "fx_boi_toan",
) -> bytes:
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    measure = ImageDraw.Draw(overlay, "RGBA")

    top_c, bot_c, border_c, hdr_c, ttl_c, body_c, ftr_c = _CARD_THEMES.get(
        theme_key, _CARD_THEMES["fx_boi_toan"]
    )

    margin_x = max(28, int(w * 0.065))
    card_w = w - margin_x * 2
    pad_x = max(28, int(w * 0.055))
    pad_y = max(22, int(w * 0.036))
    inner_w = card_w - pad_x * 2

    font_hdr = _load_font(max(20, int(w * 0.032)), style="bold")
    ttl_size = max(36, int(w * 0.068))
    font_ttl = _load_font(ttl_size, style="display")
    while ttl_size > 24 and measure.textlength(title, font=font_ttl) > inner_w:
        ttl_size -= 2
        font_ttl = _load_font(ttl_size, style="display")

    font_body = _load_font(max(20, int(w * 0.034)), style="body")
    font_ftr = _load_font(max(15, int(w * 0.023)), style="body")

    wrapped = _wrap_by_width(measure, body_lines, font_body, inner_w)

    has_footer = bool(footer and footer.strip())
    hdr_h = max(28, int(w * 0.044))
    ttl_h = max(48, int(ttl_size * 1.24))
    line_h = max(28, int(w * 0.046))
    ftr_h = max(24, int(w * 0.034)) if has_footer else 0
    gap_after_body = max(10, int(w * 0.016)) if has_footer else 0

    card_h = pad_y * 2 + hdr_h + ttl_h + len(wrapped) * line_h + gap_after_body + ftr_h
    card_h = min(card_h, int(h * 0.54))
    # Đặt thẻ thấp xuống (~5% từ đáy) để không che mặt
    bottom_safe = max(24, int(h * 0.05))
    y0 = max(24, h - card_h - bottom_safe)
    x0, x1, y1 = margin_x, w - margin_x, y0 + card_h
    cx = (x0 + x1) // 2
    radius = max(22, int(w * 0.034))

    # Đổ bóng mềm phía sau thẻ
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    s_draw = ImageDraw.Draw(shadow, "RGBA")
    s_draw.rounded_rectangle([(x0, y0 + 8), (x1, y1 + 10)], radius=radius, fill=(0, 0, 0, 145))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=14))
    overlay = Image.alpha_composite(overlay, shadow)

    # Nền gradient bo góc
    grad = _vertical_gradient(card_w, card_h, top_c, bot_c, alpha=242)
    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([(0, 0), (card_w - 1, card_h - 1)], radius=radius, fill=255)
    overlay.paste(grad, (x0, y0), mask)

    draw = ImageDraw.Draw(overlay, "RGBA")
    # Viền kép + họa tiết 4 góc giống thẻ Tarot/Bói
    draw.rounded_rectangle([(x0, y0), (x1, y1)], radius=radius, outline=border_c + (245,), width=3)
    inset = 7
    draw.rounded_rectangle(
        [(x0 + inset, y0 + inset), (x1 - inset, y1 - inset)],
        radius=max(14, radius - inset),
        outline=border_c + (155,),
        width=1,
    )
    orn_off = max(20, int(w * 0.026))
    orn_r = max(6, int(w * 0.008))
    orn_color = border_c + (185,)
    _draw_corner_ornament(draw, x0 + orn_off, y0 + orn_off, orn_r, orn_color)
    _draw_corner_ornament(draw, x1 - orn_off, y0 + orn_off, orn_r, orn_color)
    _draw_corner_ornament(draw, x0 + orn_off, y1 - orn_off, orn_r, orn_color)
    _draw_corner_ornament(draw, x1 - orn_off, y1 - orn_off, orn_r, orn_color)

    # Nội dung căn giữa toàn bộ
    cy = y0 + pad_y
    draw.text((cx, cy + hdr_h // 2), header, fill=hdr_c + (255,), font=font_hdr, anchor="mm")
    cy += hdr_h
    draw.text((cx, cy + ttl_h // 2), title, fill=ttl_c + (255,), font=font_ttl, anchor="mm")
    cy += ttl_h
    for ln in wrapped:
        if cy + line_h > y1 - pad_y - ftr_h:
            break
        draw.text((cx, cy + line_h // 2), ln, fill=body_c + (245,), font=font_body, anchor="mm")
        cy += line_h
    if has_footer:
        draw.text((cx, y1 - pad_y - ftr_h // 2), footer, fill=ftr_c + (235,), font=font_ftr, anchor="mm")

    merged = Image.alpha_composite(base, overlay).convert("RGB")
    out = io.BytesIO()
    merged.save(out, format="PNG")
    return out.getvalue()


def render_fortune_card(image_bytes: bytes, preset_id: str) -> bytes:
    """Vẽ thẻ quẻ bói ngẫu nhiên lên ảnh hoàn toàn cục bộ (miễn phí)."""
    canvas = _prepare_canvas(image_bytes)
    if preset_id == "fx_boi_so_may_man":
        lucky_pool = [
            ("SỐ 08 • PHÁT TÀI", "Hôm nay vía cực sáng, làm việc gì cũng hanh thông bất ngờ!"),
            ("SỐ 16 • LỘC NHỎ", "Có niềm vui bất ngờ vào buổi chiều, nhớ check tin nhắn nha."),
            ("SỐ 23 • BÌNH AN", "Mọi chuyện êm đềm, hợp đi dạo, uống trà sữa và chill nhẹ."),
            ("SỐ 36 • TÀI LỘC", "Hôm nay chốt kèo gì cũng dễ thành công, đừng chần chừ nữa!"),
            ("SỐ 68 • LỘC PHÁT", "Năng lượng thu hút tài lộc và tin vui đang ở mức 100%!"),
            ("SỐ 79 • THẦN TÀI", "Vía cực hên! Có thể được mời ăn hoặc nhận quà bất ngờ."),
            ("SỐ 83 • PHÁT TRIỂN", "Học hành, công việc trôi chảy bất ngờ, làm đâu xong đó."),
            ("SỐ 86 • PHÁT LỘC", "8386 mãi đỉnh! Hôm nay cứ tự tin tỏa sáng hết mình."),
            ("SỐ 88 • SONG HỶ", "Tin vui kép sắp gõ cửa: vừa có lộc ăn vừa có người nhớ."),
            ("SỐ 99 • TRƯỜNG CỬU", "Độ may mắn kịch trần, thả tim tấm này để giữ vía cả tuần!"),
        ]
        title, desc = secrets.choice(lucky_pool)
        header = FORTUNE_PRESETS[preset_id]
        return _draw_card(canvas, header, title, [desc], "", theme_key=preset_id)
    pool = _FORTUNES.get(preset_id, _FORTUNES["fx_boi_toan"])
    title, desc = secrets.choice(pool)
    header = FORTUNE_PRESETS.get(preset_id, "Quẻ Bói Hôm Nay")
    return _draw_card(canvas, header, title, [desc], "", theme_key=preset_id)


def _ask_gemini_homework(image_bytes: bytes, mime: str, api_key: str) -> str:
    model = os.getenv("GEMINI_TEXT_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    prompt = (
        "Hãy nhìn vào ảnh này. Nếu có đề bài tập (Toán, Lý, Hóa, Anh, Văn, Tin...), "
        "hãy giải thật ngắn gọn, rõ ràng bằng tiếng Việt (tối đa 6 dòng, mỗi dòng ngắn). "
        "Nếu trong ảnh KHÔNG có đề bài tập rõ ràng, chỉ trả lời đúng câu: "
        "'Không tìm thấy đề bài trong ảnh.'"
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": mime or "image/jpeg", "data": base64.b64encode(image_bytes).decode("ascii")}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 320},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise FortuneError("provider_rate_limited", "Gemini đang hết quota tạm thời.", 429) from exc
        raise FortuneError("ai_provider_failed", f"Gemini trả mã lỗi {exc.code}.", 502) from exc
    except Exception as exc:
        raise FortuneError("ai_provider_failed", "Không thể kết nối Gemini để giải bài.", 502) from exc

    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    text = " ".join(str(p.get("text", "")).strip() for p in parts if isinstance(p, dict)).strip()
    if not text:
        raise FortuneError("generation_blocked", "Không nhận được lời giải từ Gemini.", 422)
    return text


def solve_homework_on_image(image_bytes: bytes, mime: str = "image/jpeg") -> bytes:
    """Đọc đề bài trong ảnh bằng Gemini và vẽ lời giải lên thẻ dán trên ảnh."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise FortuneError("ai_not_configured", "Chưa cấu hình GEMINI_API_KEY để giải bài tập.", 503)
    canvas = _prepare_canvas(image_bytes)
    answer = _ask_gemini_homework(image_bytes, mime, api_key)
    lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
    return _draw_card(canvas, "AI Giải Bài Tập", "ĐÁP ÁN", lines, "KHON • Gemini Vision", theme_key="homework")
