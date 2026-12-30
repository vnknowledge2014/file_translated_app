(function () {
  "use strict";

  var COPY = {
    en: {
      nav_menu: "Menu",
      nav_film: "Film",
      nav_demo: "Demo",
      nav_proof: "Proof",
      nav_stages: "Stages",
      nav_metrics: "Metrics",
      nav_faq: "FAQ",
      nav_theme: "Switch color scheme",
      nav_install: "Install CLI",
      hero_title: "Translate. Intact.",
      hero_sub: "Sixteen document and visual formats reflowed inside original fonts, margins, and backgrounds on local Gemma 4 and GraphProtocol GAP v2.2.0.",
      hero_watch: "Watch with sound",
      hero_demo_cta: "Feature walkthrough",
      vid_pause: "Pause",
      vid_play: "Play",
      vid_unmute: "Sound",
      vid_muted: "Muted",
      demo_kicker: "Product Walkthrough",
      demo_title: "See every feature in motion.",
      demo_desc: "Select a chapter to jump straight into local Gemma 4 CLI translation, elastic book-scan reflow, XLIFF 2.1 review, or native GAP v2.2.0 verification.",
      ch0_title: "CLI & Local Gemma 4",
      ch0_sub: "Extract blocks, lock glossary, sign EdDSA receipt.",
      ch1_title: "Elastic Reflow & Redline",
      ch1_sub: "Wipe 1894 parchment scan and verify 100.0% PIM.",
      ch2_title: "16 Formats & XLIFF 2.1",
      ch2_sub: "Inspect PDF, infographic, poster, and segment review.",
      ch3_title: "GAP v2.2.0 & Zero-MCP",
      ch3_sub: "CostBudgetCap, BLAKE3 ArtifactRef, /mcp returns 404.",
      showcase_head: "Every margin preserved.",
      specimen_intro: "Compare verified renders straight from the InfiTrans test suite:",
      spec_poster_vi: "Poster VI",
      spec_poster_en: "Poster EN",
      spec_book_vi: "Aged book VI",
      spec_info_vi: "Infographic VI",
      spec_pdf_vi: "Book PDF VI",
      exp_label: "Target text expansion ratio",
      rk_font: "Font scale",
      rk_lead: "Line height",
      rk_track: "Tracking",
      rk_over: "Overflow",
      tab_compare: "Book scan proof",
      tab_redline: "Redline diff",
      tab_diagram: "Pipeline map",
      curtain_label: "Original to translated wipe",
      curtain_orig: "Original",
      curtain_trans: "Translated",
      redline_note: "Redline audit confirms 100.0% pixel invariance outside masked text boxes on the 1894 parchment scan.",
      stop_0: "Extract",
      stop_1: "Route Gemma 4",
      stop_2: "Elastic Typeset",
      stop_3: "Verify & Receipt",
      names_head: "Built for real formats.",
      pause_btn: "Pause cycle",
      play_btn: "Play cycle",
      stats_l1: "Verified counts,",
      stats_l2: "zero guesswork.",
      st_1: "document and visual formats including PDF, OOXML, EPUB, SVG, HTML, and TIFF",
      st_2: "parity checks passed between gemma4:31b-cloud and local gemma4:e4b",
      st_3: "percent pixel invariance outside masked text boxes on poster and parchment proofs",
      st_4: "GraphProtocol GAP v2.2.0 branch protocols with 21 compiled Cedar policies",
      st_5: "automated Rust gateway, CLI, FastAPI backend, and E2E tests green on main",
      st_6: "MCP endpoints exposed under Strict Zero-MCP policy (/mcp returns 404)",
      faq_head: "Answers before you deploy.",
      faq_1_q: "How does InfiTrans handle longer translated text?",
      faq_1_a: "Each block uses bounded font scaling, tracking, and line-height adjustments before pushing adjacent elastic seams. Nothing clips or overlaps surrounding figures or tables.",
      faq_2_q: "Does a local 4B model match the 31B cloud model?",
      faq_2_a: "Yes. Role-specific system prompts, glossary term locks, and deterministic layout checks achieved 36 of 36 passing checks across gemma4:31b-cloud and gemma4:e4b.",
      faq_3_q: "Which GraphProtocol v2.2.0 features are enabled?",
      faq_3_a: "The embedded Rust gateway enables adapter-docs, BLAKE3 ArtifactRef envelopes, CostBudgetCap pre-dispatch checks, and dual-tier A2A profiles with hardened fleet introspection gated by mTLS and admin auth.",
      faq_4_q: "Why does InfiTrans enforce Strict Zero-MCP?",
      faq_4_a: "Removing MCP endpoints cuts duplicate tool schemas and prompt-injection surfaces. External and internal agents discover operations through GAP Describe, GraphQL, A2A, and EdDSA-signed receipts.",
      faq_5_q: "Can editors review translations before export?",
      faq_5_a: "Yes. Both the CLI and web platform support XLIFF 2.1 round-trip export and import for DOCX, XLSX, PPTX, EPUB, HTML, Markdown, TXT, and CSV, plus an interactive segment review editor.",
      faq_6_q: "What ships in every tagged GitHub release?",
      faq_6_a: "Each v* tag runs automated hygiene, Cedar, CLI, backend, and frontend gates, then publishes Python wheels, static SPA bundles, GAP configuration kits, SHA-256 checksums, and a GHCR container image.",
      cta_head: "Keep every margin intact.",
      cta_sub: "Install InfiTransCLI with optional vision extras or launch the full Docker + GAP v2.2.0 stack.",
      copy_btn: "Copy command",
      copied_btn: "Copied",
      cta_btn: "Download v2.4.0",
      foot_head: "Run locally on Gemma 4.",
      foot_cta: "Open GitHub",
      foot_license: "MIT License, 2026 Mike (vnknowledge2014).",
      foot_credits: "All page renders and films generated directly from the InfiTrans test suite."
    },
    vi: {
      nav_menu: "Menu",
      nav_film: "Phim",
      nav_demo: "Demo",
      nav_proof: "Minh chứng",
      nav_stages: "Quy trình",
      nav_metrics: "Số liệu",
      nav_faq: "Hỏi đáp",
      nav_theme: "Đổi giao diện sáng tối",
      nav_install: "Cài đặt CLI",
      hero_title: "Giữ trọn bố cục.",
      hero_sub: "Mười sáu định dạng tài liệu và hình ảnh được sắp chữ lại trong đúng phông, lề và nền gốc trên Gemma 4 cục bộ và GraphProtocol GAP v2.2.0.",
      hero_watch: "Xem kèm âm thanh",
      hero_demo_cta: "Video demo tính năng",
      vid_pause: "Dừng",
      vid_play: "Phát",
      vid_unmute: "Âm thanh",
      vid_muted: "Tắt tiếng",
      demo_kicker: "Demo Sản Phẩm",
      demo_title: "Xem từng tính năng hoạt động.",
      demo_desc: "Chọn chương để chuyển thẳng tới CLI Gemma 4 cục bộ, sắp chữ đàn hồi trên sách cũ, duyệt XLIFF 2.1 hoặc xác minh GAP v2.2.0 native.",
      ch0_title: "CLI & Gemma 4 cục bộ",
      ch0_sub: "Tách khối, khóa thuật ngữ, ký biên lai EdDSA.",
      ch1_title: "Sắp chữ & Redline",
      ch1_sub: "Kéo bản quét giấy 1894, xác minh 100.0% PIM.",
      ch2_title: "16 định dạng & XLIFF 2.1",
      ch2_sub: "Xem PDF, infographic, poster và duyệt đoạn dịch.",
      ch3_title: "GAP v2.2.0 & Zero-MCP",
      ch3_sub: "CostBudgetCap, BLAKE3 ArtifactRef, /mcp trả 404.",
      showcase_head: "Bảo toàn từng lề trang.",
      specimen_intro: "So sánh các bản dịch thực tế trích trực tiếp từ bộ kiểm thử InfiTrans:",
      spec_poster_vi: "Poster VI",
      spec_poster_en: "Poster EN",
      spec_book_vi: "Sách cũ VI",
      spec_info_vi: "Infographic VI",
      spec_pdf_vi: "PDF sách VI",
      exp_label: "Tỉ lệ giãn nở ngôn ngữ đích",
      rk_font: "Tỉ lệ chữ",
      rk_lead: "Giãn dòng",
      rk_track: "Giãn ký tự",
      rk_over: "Tràn khung",
      tab_compare: "So sánh sách cũ",
      tab_redline: "Bản đồ Redline",
      tab_diagram: "Sơ đồ pipeline",
      curtain_label: "Kéo xem bản gốc sang bản dịch",
      curtain_orig: "Bản gốc",
      curtain_trans: "Bản dịch",
      redline_note: "Kiểm tra Redline xác nhận 100.0% độ bất biến pixel ngoài vùng chữ trên bản quét giấy 1894.",
      stop_0: "Tách cấu trúc",
      stop_1: "Điều phối Gemma 4",
      stop_2: "Sắp chữ đàn hồi",
      stop_3: "Xác minh & Biên lai",
      names_head: "Hỗ trợ định dạng thực.",
      pause_btn: "Tạm dừng",
      play_btn: "Tiếp tục",
      stats_l1: "Số liệu kiểm chứng,",
      stats_l2: "không ước đoán.",
      st_1: "định dạng tài liệu và hình ảnh gồm PDF, OOXML, EPUB, SVG, HTML và TIFF",
      st_2: "bài kiểm tra tương đương vượt qua giữa gemma4:31b-cloud và gemma4:e4b",
      st_3: "phần trăm bất biến pixel ngoài mặt nạ chữ trên poster và bản quét sách cũ",
      st_4: "giao thức nhánh GraphProtocol GAP v2.2.0 cùng 21 chính sách Cedar",
      st_5: "bài kiểm thử Rust gateway, CLI, FastAPI và E2E vượt qua trên nhánh main",
      st_6: "endpoint MCP được mở dưới chính sách Strict Zero-MCP (/mcp trả 404)",
      faq_head: "Giải đáp trước triển khai.",
      faq_1_q: "InfiTrans xử lý bản dịch dài hơn bản gốc như thế nào?",
      faq_1_a: "Mỗi khối văn bản tự co giãn cỡ chữ, độ giãn ký tự và chiều cao dòng có giới hạn trước khi đẩy các khe đàn hồi kế cận, tránh cắt chữ hoặc đè bảng biểu.",
      faq_2_q: "Mô hình cục bộ 4B có tương đương bản cloud 31B không?",
      faq_2_a: "Có. Bộ prompt theo vai trò, khóa thuật ngữ và kiểm tra bố cục tất định đạt 36/36 bài kiểm tra tương đương giữa gemma4:31b-cloud và gemma4:e4b.",
      faq_3_q: "Những tính năng nào của GraphProtocol v2.2.0 được bật?",
      faq_3_a: "Rust gateway nhúng bật adapter-docs, phong bì ArtifactRef BLAKE3, CostBudgetCap và cấu hình A2A hai tầng với fleet introspection bảo vệ bằng mTLS và quyền admin.",
      faq_4_q: "Vì sao InfiTrans áp dụng Strict Zero-MCP?",
      faq_4_a: "Loại bỏ endpoint MCP giúp giảm schema trùng lặp và bề mặt tiêm prompt. Agent ngoài và trong gọi qua GAP Describe, GraphQL, A2A và biên lai ký EdDSA.",
      faq_5_q: "Biên tập viên có thể rà soát trước khi xuất file không?",
      faq_5_a: "Có. Cả CLI và web app đều hỗ trợ XLIFF 2.1 hai chiều cho DOCX, XLSX, PPTX, EPUB, HTML, Markdown, TXT, CSV kèm trình chỉnh sửa từng đoạn.",
      faq_6_q: "Mỗi bản phát hành GitHub Release gồm những gì?",
      faq_6_a: "Mỗi tag v* chạy kiểm tra hygiene, Cedar, CLI, backend, frontend rồi phát hành Python wheel, bundle SPA, bộ cấu hình GAP, mã SHA-256 và image GHCR.",
      cta_head: "Giữ trọn từng lề trang.",
      cta_sub: "Cài đặt InfiTransCLI kèm gói vision hoặc chạy trọn bộ Docker + GAP v2.2.0.",
      copy_btn: "Sao chép lệnh",
      copied_btn: "Đã sao chép",
      cta_btn: "Tải v2.4.0",
      foot_head: "Chạy cục bộ với Gemma 4.",
      foot_cta: "Mở GitHub",
      foot_license: "Giấy phép MIT, 2026 Mike (vnknowledge2014).",
      foot_credits: "Toàn bộ hình ảnh và video do chính bộ kiểm thử InfiTrans xuất ra."
    }
  };

  var STAGES = [
    {
      en: { title: "Extract structure before text", proc: "Drag the slider to stage one to inspect structural extraction.", desc: "The parser reads OOXML, EPUB, PDF spans, and raster masks into typed layout blocks. Every font, margin, table border, and color stays locked." },
      vi: { title: "Tách cấu trúc trước nội dung", proc: "Kéo thanh trượt tới bước một để xem quá trình tách cấu trúc.", desc: "Bộ phân tích đọc OOXML, EPUB, span PDF và mặt nạ ảnh thành các khối bố cục có kiểu. Mọi phông chữ, lề, viền bảng và màu sắc được khóa nguyên vẹn." },
      pills: ["+LayoutBlock[]", "+FontMetrics", "~TextRuns: locked"]
    },
    {
      en: { title: "Route to Gemma 4 locally", proc: "Move the slider to stage two to compare local model routing.", desc: "The prompt router selects domain rules, glossary terms, and target language guidance. Parity checks verify matching output across gemma4:31b-cloud and gemma4:e4b." },
      vi: { title: "Điều phối tới Gemma 4 cục bộ", proc: "Di chuyển thanh trượt tới bước hai để so sánh điều phối mô hình cục bộ.", desc: "Bộ điều phối prompt chọn luật chuyên ngành, thuật ngữ và phong cách ngôn ngữ đích. Kiểm tra đồng nhất xác minh kết quả tương đương giữa gemma4:31b-cloud và gemma4:e4b." },
      pills: ["+GlossaryLock", "+ModelProfile", "~Parity: 36/36"]
    },
    {
      en: { title: "Reflow and scale without overflow", proc: "Adjust the expansion slider to test longer target text in place.", desc: "The elastic typesetter tunes font size, tracking, and line spacing within original bounds. Harmonic 2D inpainting restores aged paper and dark backgrounds." },
      vi: { title: "Căn lại chữ và tự co giãn", proc: "Chỉnh thanh trượt giãn nở để thử nghiệm văn bản dịch dài hơn tại chỗ.", desc: "Bộ sắp chữ đàn hồi tinh chỉnh cỡ chữ, giãn chữ và giãn dòng trong khung gốc. Thuật toán inpainting 2D tái tạo nền giấy cũ và nền tối." },
      pills: ["~FontSize: autofit", "~SeamPush: bounded", "-Overflow: 0 px"]
    },
    {
      en: { title: "Verify pixels and sign receipts", proc: "Set the slider to stage four to review pixel checks and receipts.", desc: "The verifier audits residue, layout drift, and pixel invariance across pages. Native GAP v2.2.0 attaches BLAKE3 ArtifactRef envelopes and EdDSA execution receipts." },
      vi: { title: "Kiểm tra pixel và ký biên lai", proc: "Đặt thanh trượt ở bước bốn để xem kiểm tra pixel và biên lai.", desc: "Bộ kiểm tra quét chữ sót, lệch bố cục và độ bất biến pixel trên từng trang. GAP v2.2.0 native đính kèm ArtifactRef BLAKE3 và biên lai EdDSA." },
      pills: ["+ArtifactRef(BLAKE3)", "+EdDSA Receipt", "-MCP: 0 endpoints"]
    }
  ];

  var DISTANCES = {
    en: [
      ["Whole page view", "Original columns, photo horizon, typography hierarchy, and metrics table remain aligned after English to Vietnamese expansion."],
      ["Typography and image edge", "Harmonic 2D inpainting preserves the sunset gradient and clean photo frame right beside Vietnamese serif and sans copy."],
      ["Aligned table cells", "Longer localized labels wrap neatly inside original cell widths while budgets, decimals, and pixel-fidelity figures stay crisp."]
    ],
    vi: [
      ["Toàn cảnh trang in", "Bố cục cột, ảnh hoàng hôn, phân cấp kiểu chữ và bảng chỉ số giữ đúng căn lề sau khi dịch từ Anh sang Việt."],
      ["Cạnh chữ và khung ảnh", "Inpainting 2D giữ nguyên dải màu hoàng hôn và viền ảnh sắc nét ngay cạnh phần tiêu đề tiếng Việt."],
      ["Ô bảng căn chỉnh đều", "Nhãn dài hơn tự xuống dòng gọn trong độ rộng ô gốc, giữ nguyên cột ngân sách và độ trung thực pixel."]
    ]
  };

  var SPECIMENS = {
    "poster-vi": { src: "assets/poster-vi.webp", w: 716, h: 922, alt: "Vietnamese translated magazine poster" },
    "poster-en": { src: "assets/poster-en.webp", w: 716, h: 922, alt: "English source magazine poster" },
    "book-vi": { src: "assets/book-vi.webp", w: 716, h: 956, alt: "Vietnamese translated aged book scan" },
    "infographic-vi": { src: "assets/infographic-vi.webp", w: 716, h: 536, alt: "Vietnamese translated dark infographic" },
    "domain-pdf-vi": { src: "assets/domain-pdf-vi.webp", w: 716, h: 860, alt: "Vietnamese translated domain modeling PDF" }
  };

  var lang = "en";
  var currentStage = 0;
  var currentDistance = 0;
  var cyclePaused = false;
  var cycleIdx = 0;

  function syncRangeTrack(input) {
    if (!input) return;
    input.style.setProperty("--attr-min", input.min || "0");
    input.style.setProperty("--attr-max", input.max || "100");
    input.style.setProperty("--control-value", input.value);
  }

  function formatTime(sec) {
    var s = Math.max(0, Math.floor(sec || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m + ":" + (r < 10 ? "0" : "") + r;
  }

  /* Theme toggle (Modern Web Guidance 2-state override) */
  var metaScheme = document.querySelector('meta[name="color-scheme"]');
  var themeBtn = document.getElementById("theme-toggle");
  function systemScheme() {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  function currentRenderedScheme() {
    var val = metaScheme.content;
    if (val === "light" || val === "dark") return val;
    return systemScheme();
  }
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var target = currentRenderedScheme() === "dark" ? "light" : "dark";
      try {
        if (target === systemScheme()) {
          localStorage.removeItem("color-scheme");
          metaScheme.content = "light dark";
        } else {
          localStorage.setItem("color-scheme", target);
          metaScheme.content = target;
        }
      } catch (err) {
        metaScheme.content = target;
      }
    });
    window.addEventListener("storage", function (ev) {
      if (ev.key === "color-scheme") {
        metaScheme.content = (ev.newValue === "light" || ev.newValue === "dark") ? ev.newValue : "light dark";
      }
    });
  }

  /* Responsive Navbar measurement */
  var header = document.getElementById("site-header");
  var headerInner = header && header.querySelector(".header-inner");
  var siteMenu = document.getElementById("site-menu");
  if (header && headerInner && siteMenu && "ResizeObserver" in window) {
    var lastWidth = 0;
    var syncNav = function () {
      var w = header.clientWidth;
      var wasOpen = false;
      try { wasOpen = siteMenu.matches(":popover-open"); } catch (e) {}
      if (!header.classList.contains("is-wide") && w <= lastWidth && lastWidth > 0) {
        lastWidth = w;
        return;
      }
      lastWidth = w;
      header.classList.add("is-measuring", "is-wide");
      siteMenu.removeAttribute("popover");
      var fits = headerInner.scrollWidth <= headerInner.clientWidth + 1;
      if (!fits) {
        header.classList.remove("is-wide");
        siteMenu.setAttribute("popover", "auto");
        if (wasOpen && siteMenu.showPopover) {
          try { siteMenu.showPopover(); } catch (e) {}
        }
      }
      requestAnimationFrame(function () {
        header.classList.remove("is-measuring");
      });
    };
    var ro = new ResizeObserver(syncNav);
    ro.observe(header);
    ro.observe(siteMenu);
    requestAnimationFrame(syncNav);
  }

  /* Launch Film Cinema Controls + WCAG reduced-motion respect */
  var launchVideo = document.getElementById("launch-video");
  var launchPlay = document.getElementById("launch-play");
  var launchMute = document.getElementById("launch-mute");
  var launchScrub = document.getElementById("launch-scrub");
  var launchTime = document.getElementById("launch-time");
  var launchReplay = document.getElementById("launch-replay");
  var launchFs = document.getElementById("launch-fs");
  var heroSoundCta = document.getElementById("hero-sound-cta");

  function syncLaunchControls() {
    if (!launchVideo) return;
    var paused = launchVideo.paused;
    var muted = launchVideo.muted;
    if (launchPlay) {
      launchPlay.classList.toggle("is-paused", paused);
      launchPlay.setAttribute("aria-label", paused ? "Play launch film" : "Pause launch film");
      var pLbl = launchPlay.querySelector(".ctrl-label");
      if (pLbl) pLbl.textContent = paused ? COPY[lang].vid_play : COPY[lang].vid_pause;
    }
    if (launchMute) {
      launchMute.classList.toggle("is-unmuted", !muted);
      launchMute.setAttribute("aria-label", muted ? "Unmute launch film" : "Mute launch film");
      var mLbl = launchMute.querySelector(".ctrl-label");
      if (mLbl) mLbl.textContent = muted ? COPY[lang].vid_unmute : COPY[lang].vid_muted;
    }
    var dur = (launchVideo.duration && isFinite(launchVideo.duration)) ? launchVideo.duration : 26;
    if (launchScrub) {
      launchScrub.max = String(dur.toFixed(1));
      launchScrub.value = String(launchVideo.currentTime.toFixed(1));
      syncRangeTrack(launchScrub);
    }
    if (launchTime) {
      launchTime.textContent = formatTime(launchVideo.currentTime) + " / " + formatTime(dur);
    }
  }

  var reducedMotionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
  function applyReducedMotion(prefersReduced) {
    if (!prefersReduced) return;
    if (launchVideo) launchVideo.pause();
    document.querySelectorAll("video[autoplay]").forEach(function (v) {
      v.removeAttribute("autoplay");
      v.pause();
    });
    syncLaunchControls();
  }
  applyReducedMotion(reducedMotionQuery.matches);
  reducedMotionQuery.addEventListener("change", function (ev) {
    applyReducedMotion(ev.matches);
  });

  if (launchVideo) {
    var ensureLaunchPreload = function () {
      if (launchVideo.preload === "none") launchVideo.preload = "auto";
    };
    var toggleLaunchPlay = function () {
      if (launchVideo.paused) {
        ensureLaunchPreload();
        var p = launchVideo.play();
        if (p && p.catch) p.catch(function () {});
      } else {
        launchVideo.pause();
      }
    };
    ["play", "pause", "volumechange", "timeupdate", "loadedmetadata"].forEach(function (evName) {
      launchVideo.addEventListener(evName, syncLaunchControls);
    });
    launchVideo.addEventListener("click", toggleLaunchPlay);
    if (launchPlay) {
      launchPlay.addEventListener("click", toggleLaunchPlay);
    }
    if (launchMute) {
      launchMute.addEventListener("click", function () {
        launchVideo.muted = !launchVideo.muted;
        if (!launchVideo.muted && launchVideo.paused) {
          ensureLaunchPreload();
          var p = launchVideo.play();
          if (p && p.catch) p.catch(function () {});
        }
      });
    }
    if (launchReplay) {
      launchReplay.addEventListener("click", function () {
        ensureLaunchPreload();
        launchVideo.currentTime = 0;
        var p = launchVideo.play();
        if (p && p.catch) p.catch(function () {});
      });
    }
    if (launchScrub) {
      launchScrub.addEventListener("input", function () {
        ensureLaunchPreload();
        launchVideo.currentTime = Number(launchScrub.value);
        syncRangeTrack(launchScrub);
      });
    }
    if (launchFs) {
      launchFs.addEventListener("click", function () {
        var target = launchVideo;
        if (target.requestFullscreen) target.requestFullscreen();
        else if (target.webkitRequestFullscreen) target.webkitRequestFullscreen();
      });
    }
    if (heroSoundCta) {
      heroSoundCta.addEventListener("click", function () {
        ensureLaunchPreload();
        launchVideo.muted = false;
        launchVideo.currentTime = 0;
        var p = launchVideo.play();
        if (p && p.catch) p.catch(function () {});
        launchVideo.scrollIntoView({ behavior: "smooth", block: "center" });
        syncLaunchControls();
      });
    }
    syncLaunchControls();

    var startDesktopAmbientLaunch = function () {
      if (!launchVideo) return;
      var desktopOk = window.matchMedia("(min-width: 901px)").matches;
      var saveData = navigator.connection && navigator.connection.saveData;
      if (!desktopOk || reducedMotionQuery.matches || saveData) return;
      if (launchVideo.preload === "none") launchVideo.preload = "metadata";
      var p = launchVideo.play();
      if (p && p.catch) p.catch(function () {});
    };
    if (document.readyState === "complete") {
      startDesktopAmbientLaunch();
    } else {
      window.addEventListener("load", startDesktopAmbientLaunch, { once: true });
    }
  }

  /* Feature Demo Walkthrough Video: Lazy-loading fallback (Modern Web Guidance) + Chapter Seeking */
  var demoVideo = document.getElementById("demo-video");
  var chapterBtns = Array.prototype.slice.call(document.querySelectorAll(".chapter-card"));
  var chapterStarts = [0, 8, 17, 24];
  var pendingChapterTime = null;

  function applyPendingChapterSeek() {
    if (!demoVideo || pendingChapterTime === null || demoVideo.readyState < 1) return;
    var target = pendingChapterTime;
    pendingChapterTime = null;
    try {
      demoVideo.currentTime = target;
    } catch (e) {}
  }

  function ensureDemoLoaded() {
    if (!demoVideo) return;
    if (demoVideo.readyState >= 1) {
      demoVideo.dataset.loaded = "1";
      return;
    }
    if (demoVideo.dataset.loaded === "1") return;
    if (demoVideo.dataset.poster) {
      demoVideo.poster = demoVideo.dataset.poster;
      delete demoVideo.dataset.poster;
    }
    if (demoVideo.dataset.preload) {
      demoVideo.preload = demoVideo.dataset.preload;
      delete demoVideo.dataset.preload;
    } else if (demoVideo.preload === "none") {
      demoVideo.preload = "metadata";
    }
    demoVideo.dataset.loaded = "1";
    demoVideo.load();
  }

  if (demoVideo && !Object.hasOwn(HTMLMediaElement.prototype, "loading") && "IntersectionObserver" in window) {
    if (demoVideo.hasAttribute("poster")) {
      demoVideo.dataset.poster = demoVideo.getAttribute("poster");
      demoVideo.removeAttribute("poster");
    }
    if (demoVideo.hasAttribute("preload") && demoVideo.getAttribute("preload") !== "none") {
      demoVideo.dataset.preload = demoVideo.getAttribute("preload");
    }
    demoVideo.preload = "none";
    var demoIO = new IntersectionObserver(function (entries, obs) {
      if (entries.some(function (e) { return e.isIntersecting; })) {
        ensureDemoLoaded();
        obs.disconnect();
      }
    }, { rootMargin: "240px 0px" });
    demoIO.observe(demoVideo);
  }

  function highlightChapter(idx) {
    chapterBtns.forEach(function (b, i) {
      b.classList.toggle("is-active", i === idx);
    });
  }

  chapterBtns.forEach(function (btn, idx) {
    btn.addEventListener("click", function () {
      var targetTime = Number(btn.getAttribute("data-time") || "0");
      highlightChapter(idx);
      if (!demoVideo) return;
      pendingChapterTime = targetTime;
      ensureDemoLoaded();
      if (demoVideo.readyState >= 1) {
        applyPendingChapterSeek();
      }
      var p = demoVideo.play();
      if (p && p.catch) p.catch(function () {});
    });
  });

  if (demoVideo) {
    demoVideo.addEventListener("loadedmetadata", applyPendingChapterSeek);
    demoVideo.addEventListener("canplay", applyPendingChapterSeek);
    demoVideo.addEventListener("timeupdate", function () {
      if (pendingChapterTime !== null) return;
      var t = demoVideo.currentTime;
      var active = 0;
      for (var i = 0; i < chapterStarts.length; i++) {
        if (t >= chapterStarts[i] - 0.1) active = i;
      }
      highlightChapter(active);
    });
  }

  /* Language switcher */
  var langBtn = document.getElementById("lang-toggle");
  function applyLang(next) {
    lang = next;
    document.documentElement.lang = next;
    var dict = COPY[next];
    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (dict[key]) el.textContent = dict[key];
    });
    var cBtn = document.getElementById("cycle-toggle");
    if (cBtn) cBtn.textContent = cyclePaused ? dict.play_btn : dict.pause_btn;
    renderStage(currentStage);
    renderDistance(currentDistance);
    syncLaunchControls();
    if (typeof setCurtain === "function" && curtainSlider) {
      setCurtain(Number(curtainSlider.value));
    }
  }
  if (langBtn) {
    langBtn.addEventListener("click", function () {
      applyLang(lang === "en" ? "vi" : "en");
    });
  }

  /* Stage slider + buttons + SVG highlight */
  var stageSlider = document.getElementById("stage-slider");
  var stageBtns = document.querySelectorAll("[data-stage-btn]");
  var pipeNodes = document.querySelectorAll("#pipeline-svg .pipe-node");

  function renderStage(idx) {
    currentStage = Math.max(0, Math.min(3, idx));
    var s = STAGES[currentStage];
    var copy = s[lang];
    document.getElementById("lab-clause").textContent = copy.title;
    document.getElementById("lab-proc").textContent = copy.proc;
    document.getElementById("lab-desc").textContent = copy.desc;
    var pills = document.getElementById("lab-pills");
    pills.textContent = "";
    s.pills.forEach(function (txt) {
      var span = document.createElement("span");
      span.className = "pill";
      span.textContent = txt;
      pills.appendChild(span);
    });
    if (stageSlider) {
      stageSlider.value = String(currentStage);
      syncRangeTrack(stageSlider);
    }
    stageBtns.forEach(function (b) {
      b.classList.toggle("is-active", Number(b.getAttribute("data-stage-btn")) === currentStage);
    });
    pipeNodes.forEach(function (node) {
      var match = Number(node.getAttribute("data-stage")) === currentStage;
      var rect = node.querySelector("rect");
      var texts = node.querySelectorAll("text");
      if (rect) {
        rect.setAttribute("fill", match ? "var(--accent)" : "var(--bg)");
        rect.setAttribute("stroke", match ? "var(--accent)" : "var(--ink)");
      }
      if (texts[0]) texts[0].setAttribute("fill", match ? "var(--accent-ink)" : "var(--ink)");
      if (texts[1]) texts[1].setAttribute("fill", match ? "var(--accent-ink)" : "var(--muted)");
    });
  }

  if (stageSlider) {
    stageSlider.addEventListener("input", function () {
      renderStage(Number(stageSlider.value));
    });
  }
  stageBtns.forEach(function (btn) {
    btn.addEventListener("click", function () {
      renderStage(Number(btn.getAttribute("data-stage-btn")));
    });
  });

  /* Live Expansion Ratio typesetter calculator */
  var expSlider = document.getElementById("expansion-slider");
  var expReadout = document.getElementById("expansion-readout");
  var roFont = document.getElementById("ro-font");
  var roLead = document.getElementById("ro-lead");
  var roTrack = document.getElementById("ro-track");
  if (expSlider) {
    var updateExp = function () {
      var val = Number(expSlider.value) / 100;
      var tag = val <= 0.92 ? "JA" : val <= 1.08 ? "EN" : val <= 1.36 ? "VI" : "DE";
      expReadout.textContent = val.toFixed(2) + "× " + tag;
      var scale = val <= 1.0 ? 100 : Math.max(76, Math.round(100 / Math.pow(val, 0.48)));
      var lead = val <= 1.0 ? 1.34 : Math.max(1.12, 1.34 - (val - 1.0) * 0.48);
      var track = val <= 1.0 ? "0.00em" : "-" + Math.min(0.03, (val - 1.0) * 0.045).toFixed(2) + "em";
      roFont.textContent = scale + "%";
      roLead.textContent = lead.toFixed(2);
      roTrack.textContent = track;
      syncRangeTrack(expSlider);
    };
    expSlider.addEventListener("input", updateExp);
    updateExp();
  }

  /* Curtain slider + direct image drag */
  var curtainBox = document.getElementById("curtain-box");
  var curtainSlider = document.getElementById("curtain-slider");
  var curtainOverlay = document.getElementById("curtain-overlay");
  var curtainReadout = document.getElementById("curtain-readout");
  function setCurtain(rawPct) {
    if (!curtainSlider || !curtainOverlay) return;
    var pct = Math.max(0, Math.min(100, Math.round(rawPct)));
    curtainSlider.value = String(pct);
    if (curtainBox) curtainBox.style.setProperty("--wipe", pct + "%");
    curtainOverlay.style.clipPath = "inset(0 " + (100 - pct) + "% 0 0)";
    if (curtainReadout) curtainReadout.textContent = pct + "%";
    curtainSlider.setAttribute(
      "aria-valuetext",
      lang === "vi"
        ? pct + "% bản gốc, " + (100 - pct) + "% bản dịch"
        : pct + "% original, " + (100 - pct) + "% translated"
    );
    syncRangeTrack(curtainSlider);
  }
  if (curtainSlider && curtainOverlay) {
    var onCurtainInput = function () { setCurtain(Number(curtainSlider.value)); };
    curtainSlider.addEventListener("input", onCurtainInput);
    curtainSlider.addEventListener("change", onCurtainInput);
    setCurtain(Number(curtainSlider.value));
    if (curtainBox) {
      var draggingCurtain = false;
      var moveFromPointer = function (ev) {
        var rect = curtainBox.getBoundingClientRect();
        if (rect.width <= 0) return;
        setCurtain(((ev.clientX - rect.left) / rect.width) * 100);
      };
      curtainBox.addEventListener("pointerdown", function (ev) {
        draggingCurtain = true;
        if (curtainBox.setPointerCapture) {
          try { curtainBox.setPointerCapture(ev.pointerId); } catch (e) {}
        }
        moveFromPointer(ev);
      });
      curtainBox.addEventListener("pointermove", function (ev) {
        if (!draggingCurtain) return;
        moveFromPointer(ev);
      });
      var endCurtainDrag = function () { draggingCurtain = false; };
      curtainBox.addEventListener("pointerup", endCurtainDrag);
      curtainBox.addEventListener("pointercancel", endCurtainDrag);
    }
  }
  syncRangeTrack(stageSlider);

  /* Accessible tabs with hidden="until-found" + beforematch */
  var tabs = Array.prototype.slice.call(document.querySelectorAll('[role="tab"]'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('[role="tabpanel"]'));
  function selectTab(target) {
    tabs.forEach(function (t, i) {
      var active = t === target;
      t.setAttribute("aria-selected", active ? "true" : "false");
      t.setAttribute("tabindex", active ? "0" : "-1");
      var p = panels[i];
      if (active) {
        p.removeAttribute("hidden");
        p.setAttribute("tabindex", "0");
      } else {
        p.hidden = "until-found";
        p.removeAttribute("tabindex");
      }
    });
  }
  tabs.forEach(function (t, i) {
    t.setAttribute("tabindex", i === 0 ? "0" : "-1");
    t.addEventListener("click", function () { selectTab(t); });
    t.addEventListener("keydown", function (ev) {
      var cur = tabs.indexOf(t);
      if (ev.key === "ArrowRight") {
        var nxt = tabs[(cur + 1) % tabs.length];
        selectTab(nxt);
        nxt.focus();
      } else if (ev.key === "ArrowLeft") {
        var prv = tabs[(cur - 1 + tabs.length) % tabs.length];
        selectTab(prv);
        prv.focus();
      }
    });
    panels[i].addEventListener("beforematch", function () { selectTab(t); });
  });

  /* Showcase three-distance zoom & specimen switcher */
  var shutterFrame = document.getElementById("shutter-frame");
  var showcaseImg = document.getElementById("showcase-img");
  var captionDist = document.getElementById("caption-distance");
  var captionBody = document.getElementById("caption-body");

  function renderDistance(d) {
    currentDistance = d;
    if (shutterFrame) shutterFrame.setAttribute("data-zoom", String(d));
    var pair = DISTANCES[lang][d] || DISTANCES.en[0];
    if (captionDist) captionDist.textContent = pair[0];
    if (captionBody) captionBody.textContent = pair[1];
  }

  document.querySelectorAll(".specimen-thumb").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var key = btn.getAttribute("data-spec");
      var info = SPECIMENS[key];
      if (!info || !showcaseImg) return;
      showcaseImg.src = info.src;
      showcaseImg.width = info.w;
      showcaseImg.height = info.h;
      showcaseImg.alt = info.alt;
      document.querySelectorAll(".specimen-thumb").forEach(function (b) {
        b.classList.toggle("is-active", b === btn);
      });
      renderDistance(0);
    });
  });

  if ("IntersectionObserver" in window) {
    var markers = document.querySelectorAll(".showcase-markers .marker");
    var distIO = new IntersectionObserver(function (entries) {
      var best = null;
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          if (!best || entry.intersectionRatio > best.intersectionRatio) best = entry;
        }
      });
      if (best) {
        renderDistance(Number(best.target.getAttribute("data-distance")));
      }
    }, { threshold: [0.35, 0.6] });
    markers.forEach(function (m) { distIO.observe(m); });
    renderDistance(0);

    if (shutterFrame) {
      var shutterIO = new IntersectionObserver(function (entries, obs) {
        if (entries[0].isIntersecting) {
          shutterFrame.classList.add("is-visible");
          obs.disconnect();
        }
      }, { threshold: 0.15 });
      shutterIO.observe(shutterFrame);
    }

    var revealItems = document.querySelectorAll(".reveal-item");
    var revealIO = new IntersectionObserver(function (entries, obs) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          var parent = entry.target.closest(".reveal-group");
          var delay = 0;
          if (parent) {
            var siblings = Array.prototype.slice.call(parent.querySelectorAll(".reveal-item"));
            delay = Math.max(0, siblings.indexOf(entry.target)) * 55;
          }
          entry.target.style.transitionDelay = delay + "ms";
          entry.target.classList.add("is-revealed");
          obs.unobserve(entry.target);
        }
      });
    }, { threshold: 0.01, rootMargin: "0px 0px 120px 0px" });
    revealItems.forEach(function (el) { revealIO.observe(el); });
  } else {
    document.querySelectorAll(".reveal-item").forEach(function (el) {
      el.classList.add("is-revealed");
    });
    if (shutterFrame) shutterFrame.classList.add("is-visible");
  }

  /* Format & protocol cycle with WCAG 2.2.2 Pause/Play control */
  var nameItems = Array.prototype.slice.call(document.querySelectorAll("#names-stream .name-item"));
  var cycleBtn = document.getElementById("cycle-toggle");
  if (reducedMotionQuery.matches) {
    cyclePaused = true;
    if (cycleBtn) cycleBtn.textContent = COPY[lang].play_btn;
  }
  function stepNames() {
    if (cyclePaused || !nameItems.length) return;
    nameItems[cycleIdx].classList.remove("is-lit");
    cycleIdx = (cycleIdx + 1) % nameItems.length;
    nameItems[cycleIdx].classList.add("is-lit");
  }
  setInterval(stepNames, 2000);
  if (cycleBtn) {
    cycleBtn.addEventListener("click", function () {
      cyclePaused = !cyclePaused;
      cycleBtn.textContent = cyclePaused ? COPY[lang].play_btn : COPY[lang].pause_btn;
    });
  }

  /* Copy install command */
  var copyBtn = document.getElementById("copy-cmd");
  var installCmd = document.getElementById("install-cmd");
  if (copyBtn && installCmd) {
    copyBtn.addEventListener("click", function () {
      var text = installCmd.textContent;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () {
          copyBtn.textContent = COPY[lang].copied_btn;
          setTimeout(function () { copyBtn.textContent = COPY[lang].copy_btn; }, 1800);
        });
      }
    });
  }
})();
