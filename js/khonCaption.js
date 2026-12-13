// ============================================================
// KHON168 • Local Caption Bridge & Kho Quote Riêng (Breaking News & Quote)
// Endpoint: /generateCaption (không cần gọi AI / Backend)
// Mỗi lần chạm vào thẻ Quote / Breaking News sẽ random một câu mới.
// ============================================================
(function () {
  if (typeof $request === "undefined" || !$request) return $done({});
  if (($request.method || "POST").toUpperCase() !== "POST") return $done({});

  var raw = typeof $request.body === "string" ? $request.body : "";
  var parsed = {};
  try { parsed = raw ? JSON.parse(raw) : {}; } catch (e) { parsed = {}; }
  var d = parsed && parsed.data && typeof parsed.data === "object"
    ? parsed.data
    : (parsed && typeof parsed === "object" ? parsed : {});

  var reqHeaders = ($request && $request.headers) || {};
  var accept = "";
  Object.keys(reqHeaders).some(function (k) {
    if (k.toLowerCase() === "accept") { accept = String(reqHeaders[k] || ""); return true; }
    return false;
  });
  var wantsStream = /text\/event-stream/i.test(accept);

  var textBlob = raw || JSON.stringify(d);
  var isNews = /breaking[_ -]*news|live[_ -]*now|tin nóng|headline/i.test(textBlob);

  var QUOTES = [
  // === ĐỘNG LỰC & SỰ NGHIỆP ===
    { quote: "Muốn lương 10.000 USD, hãy tắt điện thoại đi và bớt hóng các bình luận trên mạng xã hội.", author: "Hoàng Nam Tiến" },
    { quote: "Học tập suốt đời không phải là khẩu hiệu, mà là điều kiện để không bị đào thải.", author: "Hoàng Nam Tiến" },
    { quote: "Muốn ngồi ở vị trí không ai ngồi được thì phải chịu được cảm giác không ai chịu được.", author: "Sơn Tùng M-TP" },
    { quote: "Khác biệt hay là chết.", author: "Đặng Lê Nguyên Vũ" },
    { quote: "Khi cùng một lúc không thể làm được nhiều việc, thì hãy làm một việc nhưng thật xuất sắc.", author: "Đặng Lê Nguyên Vũ" },
    { quote: "Làm gì cũng phải làm đến nơi đến chốn, đã không làm thì thôi, đã làm phải đứng đầu.", author: "Phạm Nhật Vượng" },
    { quote: "Không có gì là không thể, vấn đề là có dám làm và biết cách làm hay không.", author: "Phạm Nhật Vượng" },
    { quote: "Trong nguy luôn có cơ, quan trọng là bạn có đủ bản lĩnh để nắm lấy cơ hội đó hay không.", author: "Trương Gia Bình" },
    { quote: "Đừng làm việc chăm chỉ, hãy làm việc thông minh.", author: "Shark Thái Vân Linh" },
    { quote: "Thất bại chỉ là một trạm dừng chân để bạn học hỏi trước khi bước tiếp.", author: "Shark Thái Vân Linh" },
    { quote: "Tôi không đầu tư vào ý tưởng, tôi đầu tư vào con người thực thi ý tưởng đó.", author: "Shark Nguyễn Xuân Phú" },
    { quote: "Áp lực tạo nên kim cương.", author: "Nguyễn Thúc Thùy Tiên" },
    { quote: "Đừng để xuất phát điểm quyết định điểm đến của bạn.", author: "Nguyễn Thúc Thùy Tiên" },
    { quote: "Tôi làm được, bạn cũng làm được!", author: "H'Hen Niê" },
    { quote: "Không có con đường nào trải đầy hoa hồng, nhưng mỗi bước đi đều cho ta một bài học.", author: "Khánh Vy" },
    { quote: "Đường dài mới biết ngựa hay, phim hay phải chờ đoạn kết.", author: "Hoàng Thùy" },
    { quote: "Bản lĩnh của người đàn ông là im lặng trước giông bão và chứng minh bằng hành động.", author: "Jack - J97" },
    { quote: "Quyền và nhiệm vụ duy nhất của người nghệ sĩ khi bước lên sân khấu là cống hiến hết mình và tỏa sáng rực rỡ.", author: "Tóc Tiên" },
    { quote: "Hôm nay khắc nghiệt, ngày mai còn khắc nghiệt hơn, nhưng ngày kia sẽ là ngày tuyệt vời.", author: "Jack Ma" },
    { quote: "Nếu bạn không bỏ cuộc, bạn vẫn còn cơ hội. Bỏ cuộc chính là thất bại lớn nhất.", author: "Jack Ma" },
    { quote: "Nếu bạn không tìm ra cách kiếm tiền ngay cả khi đang ngủ, bạn sẽ phải làm việc cho đến chết.", author: "Warren Buffett" },
    { quote: "Rủi ro đến từ việc bạn không biết mình đang làm gì.", author: "Warren Buffett" },
    { quote: "Stay hungry, stay foolish.", author: "Steve Jobs" },
    { quote: "Your time is limited, so don't waste it living someone else's life.", author: "Steve Jobs" },
    { quote: "When something is important enough, you do it even if the odds are not in your favor.", author: "Elon Musk" },
    { quote: "It is fine to celebrate success, but it is more important to heed the lessons of failure.", author: "Bill Gates" },
    { quote: "I knew that if I failed I wouldn't regret that, but I knew the one thing I might regret is not trying.", author: "Jeff Bezos" },
    { quote: "Success is not final, failure is not fatal: it is the courage to continue that counts.", author: "Winston Churchill" },
    { quote: "The only way to do great work is to love what you do.", author: "Steve Jobs" },
    { quote: "It always seems impossible until it's done.", author: "Nelson Mandela" },

    // === ĐẠO ĐỨC, NHÂN SINH & TRIẾT LÝ SỐNG ===
    { quote: "Sống trong đời sống cần có một tấm lòng, để làm gì em biết không? Để gió cuốn đi.", author: "Trịnh Công Sơn" },
    { quote: "Người giàu không phải là người có nhiều tiền, mà là người biết dùng tiền để tạo ra giá trị.", author: "Đặng Lê Nguyên Vũ" },
    { quote: "Khi bạn làm mọi thứ bằng cái tâm, khán giả sẽ tự khắc cảm nhận được.", author: "Mỹ Tâm" },
    { quote: "Thất bại lớn nhất của đời người là đánh mất chính mình.", author: "TS. Lê Thẩm Dương" },
    { quote: "Học không chơi đánh rơi tuổi trẻ, chơi không học bán rẻ tương lai.", author: "TS. Lê Thẩm Dương" },
    { quote: "Sống ở đời phải biết mình là ai, đừng bao giờ ảo tưởng sức mạnh.", author: "Độ Mixi" },
    { quote: "Đừng như hoa dâm bụt, có đỏ mà không có thơm.", author: "Hoàng Thùy" },
    { quote: "Nếu bạn không làm gì sai, bạn không việc gì phải giải thích với cả thế giới.", author: "Trấn Thành" },
    { quote: "Thương hiệu của bạn là những gì người khác nói về bạn khi bạn không có mặt ở đó.", author: "Jeff Bezos" },
    { quote: "Nghệ thuật không phải là ánh trăng lừa dối, nghệ thuật là tiếng đau khổ kia thoát ra từ những kiếp lầm than.", author: "NSƯT Thành Lộc" },
    { quote: "Muốn đi nhanh hãy đi một mình, muốn đi xa hãy đi cùng nhau, nhưng muốn đi tới đích phải có người dẫn đường.", author: "Trương Gia Bình" },
    { quote: "Người ta chỉ thực sự trưởng thành khi biết chấp nhận những điều không hoàn hảo.", author: "Hà Anh Tuấn" },
    { quote: "Đừng cố gắng trở thành bản sao của bất kỳ ai, hãy là phiên bản tốt nhất của chính mình.", author: "Hà Anh Tuấn" },
    { quote: "Khi bạn nghèo, hãy tiêu tiền cho người khác; khi bạn giàu, hãy tiêu tiền cho bản thân.", author: "Jack Ma" },
    { quote: "Đừng bao giờ đánh giá một người phụ nữ qua những lời đồn đại.", author: "Hồ Ngọc Hà" },
    { quote: "Be the change that you wish to see in the world.", author: "Mahatma Gandhi" },
    { quote: "In the end, we only regret the chances we didn't take.", author: "Lewis Carroll" },
    { quote: "Integrity is doing the right thing, even when no one is watching.", author: "C.S. Lewis" },

    // === TÂM LÝ, CHỮA LÀNH & BẢN LĨNH ===
    { quote: "Bình yên nhất là khi không còn muốn hơn thua với cuộc đời.", author: "Hồ Ngọc Hà" },
    { quote: "Hãy sống như một trái dứa: đầu đội vương miện, dáng đứng hiên ngang, bên ngoài gai góc nhưng bên trong ngọt ngào.", author: "Minh Tú" },
    { quote: "Hạnh phúc không phải là đích đến, mà là hành trình chúng ta đang đi.", author: "Mỹ Tâm" },
    { quote: "Mỗi ngày tôi chọn một niềm vui, chọn những bông hoa và những nụ cười.", author: "Trịnh Công Sơn" },
    { quote: "Đừng tuyệt vọng, tôi ơi đừng tuyệt vọng.", author: "Trịnh Công Sơn" },
    { quote: "Đôi khi hôm qua thất tình thì hôm nay vẫn phải lên sân khấu hát một bài thật vui.", author: "Tóc Tiên" },
    { quote: "Nếu cuộc đời ném cho bạn sự im lặng, hãy biến nó thành âm nhạc.", author: "Jack - J97" },
    { quote: "Phụ nữ đẹp nhất khi không thuộc về ai, nhưng giàu nhất khi thuộc về chính mình.", author: "Ngọc Trinh" },
    { quote: "Cuộc sống vốn không công bằng, hãy tập làm quen với điều đó.", author: "Bill Gates" },
    { quote: "Mình thích thì mình làm thôi.", author: "Sơn Tùng M-TP" },
    { quote: "Tất cả những gì em làm hôm nay đều là vì bản thân em.", author: "Hương Giang" },
    { quote: "Trên đời này cái quái gì cũng có thể xảy ra.", author: "Mai Ngô" },
    { quote: "Cứ đi rồi sẽ đến, cứ gõ cửa rồi cửa sẽ mở.", author: "Khánh Vy" },
    { quote: "Lương tháng 7-8 triệu sống cũng đủ rồi, quan trọng là mình thấy vui.", author: "Độ Mixi" },
    { quote: "You cannot control what happens to you, but you can control your attitude toward what happens to you.", author: "Brian Tracy" },
    { quote: "Happiness depends upon ourselves.", author: "Aristotle" },
    { quote: "Everything you can imagine is real.", author: "Pablo Picasso" },

    // === TÌNH CẢM & CÁC MỐI QUAN HỆ ===
    { quote: "Đừng vì trời đang đông, thiếu bàn tay ấm mà chúng ta vội vàng.", author: "Hoàng Nam Tiến" },
    { quote: "Nếu cả thế giới này phản bội ba thì mẹ sẽ vì ba mà phản bội lại cả thế giới.", author: "Thủy Tiên" },
    { quote: "Độc thân không phải là ế, mà là đang chờ người tử tế để yêu.", author: "Bích Phương" },
    { quote: "Gu của tôi là đàn ông lớn tuổi, chững chạc, có thể là chỗ dựa vững chắc, an toàn.", author: "Ngọc Trinh" },
    { quote: "Phụ nữ thông minh là người biết mình muốn gì và cần làm gì.", author: "Hương Giang" },
    { quote: "Anh không ngại việc ra Hà Nội, anh chỉ cần có lý do thôi.", author: "PewPew" },
    { quote: "Ai rồi cũng khác.", author: "Lệ Quyên" },
    { quote: "Đom đóm nhỏ bé nhưng khi bay cùng nhau sẽ thắp sáng cả bầu trời.", author: "Jack - J97" },
    { quote: "Yêu nhau không phải là nhìn nhau, mà là cùng nhau nhìn về một hướng.", author: "Antoine de Saint-Exupéry" },
    { quote: "Hạnh phúc lớn nhất ở đời là có thể tin chắc rằng ta được yêu thương.", author: "Victor Hugo" },
    { quote: "Tình yêu không làm cho thế giới quay tròn. Tình yêu là thứ khiến chuyến đi trở nên đáng giá.", author: "Franklin P. Jones" },
    { quote: "Trong tình yêu, người nào không được yêu mới là người thừa.", author: "Bảo Ninh" },
    { quote: "To love and be loved is to feel the sun from both sides.", author: "David Viscott" },
    { quote: "We accept the love we think we deserve.", author: "Stephen Chbosky" },
    { quote: "The best thing to hold onto in life is each other.", author: "Audrey Hepburn" }
  ];

  var NEWS = [
    { headline: "CẢNH BÁO: PHÁT HIỆN NGƯỜI QUÁ XINH ĐANG XEM LOCKET", subtext: "Đề nghị thả tim ngay lập tức", category: "BREAKING NEWS" },
    { headline: "TIN KHẨN: ĐỘ HỢP ĐI CÀ PHÊ HÔM NAY ĐẠT 100%", subtext: "Lên đồ ra phố ngay thôi", category: "LIVE NOW" },
    { headline: "BẢN TIN TRƯA: TÀI KHOẢN ĐANG THÈM TRÀ SỮA CẤP ĐỘ 5", subtext: "Cần một ly full topping giải cứu", category: "TIN NÓNG" },
    { headline: "TIN MỚI NHẬN: CHỦ TÀI KHOẢN ĐANG CỰC KỲ RẢNH RỖI", subtext: "Nhắn tin rủ đi chơi ngay", category: "BREAKING NEWS" },
    { headline: "THÔNG BÁO KHẨN: PIN NGƯỜI DÙNG CÒN 1%, CẦN NẠP MOOD", subtext: "Gửi ngay một tấm ảnh đáng yêu", category: "LIVE NOW" },
    { headline: "DỰ BÁO THỜI TIẾT: TRỜI ĐẸP TUYỆT ĐỈNH ĐỂ ĐI LƯỢN", subtext: "Nhiệt độ 26°C • Độ chill tối đa", category: "TIN NÓNG" },
    { headline: "TIN ĐỘC QUYỀN: BẠN THÂN VỪA LƯU ẢNH DÌM CỦA BẠN", subtext: "Tỷ lệ đăng lên story rất cao", category: "BREAKING NEWS" },
    { headline: "CẬP NHẬT TRỰC TIẾP: ĐANG BẬN TƯƠNG TƯ AI ĐÓ", subtext: "Tín hiệu bật đèn xanh 99%", category: "LIVE NOW" },
    { headline: "KHẨN CẤP: NÃO ĐÃ NGHỈ LÀM NHƯNG TAY VẪN ONLINE", subtext: "Chế độ sinh tồn bằng cà phê sữa", category: "BREAKING NEWS" },
    { headline: "PHÁT HIỆN ĐỘNG CHẤN: HÔM NAY TỰ DƯNG ĐẸP BẤT THƯỜNG", subtext: "Không chụp 100 tấm là có lỗi với cam", category: "LIVE NOW" },
    { headline: "TIN VỈA HÈ: VÍ TIỀN ĐANG BÁO ĐỘNG ĐỎ CUỐI THÁNG", subtext: "Ai mời đi ăn là đi liền không suy nghĩ", category: "TIN NÓNG" },
    { headline: "TRỰC TIẾP: DEADLINE ĐANG CHẠY TỚI VỚI VẬN TỐC ÁNH SÁNG", subtext: "Tâm bất biến giữa dòng đời vạn biến", category: "LIVE NOW" },
    { headline: "CẢNH BÁO ĐỎ: MỨC ĐỘ DELULU ĐÃ VƯỢT NGƯỠNG CHO PHÉP", subtext: "Người ấy rep tin nhắn một cái là cười cả ngày", category: "BREAKING NEWS" },
    { headline: "TIN MỚI: HỘI BẠN THÂN ĐANG CHỜ KÈO ĐI CHƠI TỐI NAY", subtext: "Lên đồ lẹ không lại bị boom kèo", category: "TIN NÓNG" },
    { headline: "BẢN TIN ĐÊM: MẮT THÌ BUỒN NGỦ NHƯNG LƯỚT TIKTOK VẪN KHỎE", subtext: "Chúc ngủ ngon lần thứ N trong đêm", category: "LIVE NOW" },
    { headline: "SIÊU HOT: PHÁT HIỆN CHIẾN THẦN CHỤP ẢNH GÁNH CẢ TEAM", subtext: "KDA 99/0/99 • Không trượt tấm nào", category: "BREAKING NEWS" },
    { headline: "TIN NÓNG: NHIỆT ĐỘ THỜI TIẾT NÓNG KHÔNG BẰNG VISUAL NÀY", subtext: "Cảnh báo chói mắt khi xem ảnh", category: "TIN NÓNG" },
    { headline: "CẬP NHẬT NHANH: TRẠNG THÁI HIỆN TẠI LÀ ĐANG CHILL HẾT NẤC", subtext: "Không nhận áp lực, chỉ nhận trà sữa", category: "LIVE NOW" },
    { headline: "BÁO ĐỘNG: CHỦ TÀI KHOẢN VỪA ĐỔI MOOD SANG HỆ VUI VẺ", subtext: "Gửi tim để duy trì năng lượng tích cực", category: "BREAKING NEWS" },
    { headline: "TIN ĐỘC LẠ: NGỒI IM KHÔNG LÀM GÌ CŨNG THẤY MỆT", subtext: "Cần một chuyến đi biển gấp", category: "TIN NÓNG" },
    { headline: "TRỰC TIẾP TỪ HIỆN TRƯỜNG: ĐANG ĐỢI AI ĐÓ CHỦ ĐỘNG NHẮN TIN", subtext: "Đèn xanh đang bật sáng chói", category: "LIVE NOW" },
    { headline: "THÔNG CÁO BÁO CHÍ: TỪ NAY CHỈ SỐNG LOWKEY VÀ XINH ĐẸP", subtext: "Ai hỏi thì bảo đang bận tỏa sáng", category: "BREAKING NEWS" }
  ];

  function pick(arr, storeKey) {
    if (!arr.length) return {};
    if (arr.length === 1) return arr[0];
    var lastIdx = -1;
    try { lastIdx = Number($persistentStore.read(storeKey)); } catch (e) {}
    var idx = Math.floor(Math.random() * arr.length);
    if (idx === lastIdx) idx = (idx + 1 + Math.floor(Math.random() * (arr.length - 1))) % arr.length;
    try { $persistentStore.write(String(idx), storeKey); } catch (e) {}
    return arr[idx];
  }

  var pickedQuote = pick(QUOTES, "khon_last_quote_idx");
  var pickedNews = pick(NEWS, "khon_last_news_idx");

  function defaultValue(key, schema) {
    if (schema && Array.isArray(schema.enum) && schema.enum.length) return schema.enum[0];
    if (key === "category") return pickedNews.category;
    if (/^(author|author_name|attribution|source)$/i.test(key)) return pickedQuote.author;
    if (/^(subtext|subtitle|description|detail)$/i.test(key)) return isNews ? pickedNews.subtext : pickedQuote.author;
    if (/^(headline|title)$/i.test(key)) return isNews ? pickedNews.headline : pickedQuote.quote;
    return isNews ? pickedNews.headline : pickedQuote.quote;
  }

  function buildFromSchema(s, key) {
    if (!s || typeof s !== "object") return defaultValue(key, null);
    if (s.type === "array") {
      var minItems = Number(s.minItems && s.minItems.value !== undefined ? s.minItems.value : s.minItems) || 1;
      var arr = [];
      for (var i = 0; i < Math.max(1, Math.min(minItems, 3)); i++) {
        arr.push(buildFromSchema(s.items || { type: "string" }, key));
      }
      return arr;
    }
    if (s.type === "object" || (s.properties && typeof s.properties === "object")) {
      var out = {};
      var props = s.properties || {};
      Object.keys(props).forEach(function (k) {
        out[k] = buildFromSchema(props[k], k);
      });
      return out;
    }
    return defaultValue(key, s);
  }

  var fmt = d.response_format || d.responseFormat;
  var nested = fmt && typeof fmt === "object" ? (fmt.json_schema || fmt) : null;
  var captionValue;
  if (nested && nested.schema && typeof nested.schema === "object") {
    captionValue = JSON.stringify(buildFromSchema(nested.schema, "caption"));
  } else {
    captionValue = isNews
      ? pickedNews.headline
      : (pickedQuote.quote + "\n— " + pickedQuote.author);
  }

  var resultJson = JSON.stringify({ result: { caption: captionValue } });
  $done({
    response: {
      status: 200,
      headers: {
        "Content-Type": wantsStream ? "text/event-stream; charset=utf-8" : "application/json; charset=utf-8",
        "Cache-Control": "no-store"
      },
      body: wantsStream ? ("data: " + resultJson + "\n\n") : resultJson,
    },
  });
})();
