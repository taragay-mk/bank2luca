# bank2luca

[![CI](https://github.com/taragay-mk/bank2luca/actions/workflows/ci.yml/badge.svg)](https://github.com/taragay-mk/bank2luca/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/taragay-mk/bank2luca)](https://github.com/taragay-mk/bank2luca/releases/latest)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Türkiye bankalarına ait hesap ekstrelerini (CSV / XLSX / dijital PDF), **Luca MMP** ile uyumlu **14 sütunlu (A:N) MF mahsup fişi** Excel dosyalarına dönüştüren CLI aracı.

- **Sıfır `pandas` bağımlılığı** — yalnızca `openpyxl`, `httpx`, `rich`, `pdfplumber` ve Python 3.11+ standart kütüphanesi.
- **Taşınabilir mimari** — gömülü TOML profilleri, rol bazlı `default_rules.toml` (sabit alt hesap kodu yok), 70 bankalık TCMB 2026 katılımcı kayıt defteri (`assets/tcmb_banks.toml`), `Decimal` Türkçe sayı desteği, `utf-8-sig`/`cp1254` + `\r\n`/`\r` CSV normalizasyonu, mojibake onarımı ve SHA-256 tabanlı `ingested_files` takibi.
- **Ön-filtre + Kural + Hafıza + Öğrenme + Opsiyonel Ollama** — çok sayfalı güncel defter (`e-Defter` / `Yevmiye XLSX` / `102 Muavin`) ve iki turlu çapraz virman ön-elemesi, yürüyen bakiye (`Bakiye`) süreklilik ve `646`/`656` kur farkı inceleme uyarıları, TCMB günlük kur çekimi (15 günlük tatil geri araması), circuit-breaker korumalı yerel Ollama önerisi (ham açıklama göndermeden maskeleme), salt-okunur `verify` doğrulaması ve KVKK/GDPR `forget` komutu.

## Kurulum

```bash
uv sync
```

## Kullanım

### Parametresiz PWD (Otomatik Keşif) Akışı

Ekstre, mizan/hesap planı ve varsa e-Defter XML/ZIP, Luca Yevmiye XLSX veya `*muavin*.xlsx` dosyalarının bulunduğu klasörde:

```bash
# Tam akış (Ollama açıksa veya yerel kuruluysa otomatik kullanılır)
uv run bank2luca

# Diske dosya yazmadan keşif ve katman dağılımı önizlemesi
uv run bank2luca --dry-run

# Tam deterministik / offline çalışma (Ollama ve TCMB kapalı)
uv run bank2luca --no-llm --no-tcmb

# Defterde zaten kayıtlı hareketleri de yeniden işle
uv run bank2luca --include-booked --force
```

### Alt Komutlar

```bash
# Tek bir ekstreyi belirli profil ve hesap kodu ile çalıştır
uv run bank2luca run ekstre.csv -p signed_amount -b 102.XX.XXX -c mizan.xlsx

# Dry-run, TCMB tarih kuralı ve Ollama otomatik başlatma kontrolü
uv run bank2luca run ekstre.xlsx -c mizan.xlsx --dry-run --tcmb-date-mode prev-business-day --no-auto-start-ollama

# GİB e-Defter XML/ZIP veya Luca Yevmiye XLSX dosyasından öğren
uv run bank2luca learn yevmiye.xml edefter.zip luca_yevmiye.xlsx

# Özelleştirilebilir yeni banka profili şablonu oluştur
uv run bank2luca profile-init ozel_banka --base standard -b 102.XX.XXX

# Hafızayı dışa / içe aktar (birleştir)
uv run bank2luca export hafiza_yedek.json
uv run bank2luca import hafiza_yedek.json

# Hafızadan desenle eşleşen açıklama ve banka kayıtlarını sil (KVKK/GDPR)
uv run bank2luca forget "ornek firma" --dry-run
uv run bank2luca forget "ornek firma"

# Luca'ya aktarmadan önce fiş XLSX çıktılarını salt-okunur doğrula (boşsa output/*_luca*.xlsx)
uv run bank2luca verify
uv run bank2luca verify output/20261228_ekstre_luca_fis.xlsx --max-rows 400
```

### Başlıca CLI Bayrakları

| Bayrak | Açıklama |
| --- | --- |
| `-p, --profile` | Banka profili adı veya TOML yolu (boşsa otomatik algılanır) |
| `-b, --bank-account` | Varsayılan `102.*` hesap kodu (boşsa akıllı eşleştirme / numaralı menü) |
| `--dry-run` | Diske hiçbir dosya yazmadan keşif ve katman önizlemesi yapar |
| `--force` | Daha önce SHA-256 ile atlanan dosyayı yeniden işler **ve bu çalıştırmadaki tüm ekstreler için önceki `output/*_luca*.xlsx` filtresini kapatır** (örtüşen ekstrelerde çift kayıt riski!) |
| `--include-booked` | Güncel defterde kayıtlı görünen banka hareketlerini de işler |
| `--no-llm` | Ollama LLM öneri katmanını kapatır |
| `--no-auto-start-ollama` | Ollama kapalıysa arka planda otomatik `ollama serve` başlatmaz |
| `--ollama-url` / `--model` | Ollama adresi ve model adı (`http://` yalnızca loopback: `127.0.0.1`, `localhost`, `::1`; uzak adreslerde `https://` zorunlu) |
| `--allow-remote-llm` | Uzak `https://` Ollama adresine maskelenmiş açıklama ve aday hesap adları gönderimine açık onay verir |
| `--no-tcmb` | TCMB kur sorgusunu kapatır (tam offline mod) |
| `--tcmb-date-mode` | `prev-business-day` (varsayılan) veya `same-day` |

### Ekstre Temizlemeden Kaldığı Yerden Devam (Booked Ledger Ön-Filtresi)

Bazı bankalar haftalık, bazıları aylık veya farklı sıklıkta işlendiğinde ekstreleri elle kırpmanıza gerek yoktur. Klasörde e-Defter XML/ZIP, Luca Yevmiye XLSX veya `102` Muavin XLSX bulunduğunda `bank2luca` (`e-Defter > Yevmiye > Muavin` önceliğiyle) her `102.*` hesabı için `(hesap, tarih, yön, tutar)` bazında **1-1 tüketimli (`multiset`)** eşleştirme yapar:

- Defterde zaten kayıtlı olan hareketler **atlandı (`booked`)** olarak inceleme raporuna düşer (`Fiş No` bilgisiyle); **yalnızca henüz fişe girmemiş hareketler** Luca fişine yazılır.
- Aynı gün ve aynı tutarda birden fazla hareket varsa (ör. ikisinden yalnızca biri işlenmişse) **yalnızca kayıtlı olan 1 satır** atlanır, diğeri işlenir.
- `--include-booked` bayrağı verildiğinde bu ön-eleme kapanır; ancak defter indeksi çapraz `102.*` virman ve parçalı (FAST) grup-toplamı eşleştirmesi için arka planda kullanılmaya devam eder.
- **Yeniden çalıştırma (`SHA-256` ve `--force`):** Değişmemiş bir ekstre aynı klasörde tekrar çalıştırıldığında `SHA-256` özeti sayesinde otomatik atlanır. `--force` bayrağı ekstreyi yeniden üretir, ancak o çalıştırmadaki **tüm ekstreler için** önceki `output/*_luca*.xlsx` ön-filtresini devre dışı bırakır; örtüşen ekstreler varsa çift kayıt riskini önlemek için yalnızca gerektiğinde kullanın.

> [!WARNING]
> **İnceleme Gerekli (`EVET`) olarak işaretlenen `booked` satırları için manuel kontrol zorunludur:** Sarı renkle işaretlenmiş `booked` satırları üretilen Luca fiş dosyasına (`*_luca*.xlsx`) **dahil edilmez**. Aynı gün/tutarlı belirsiz eşleşmeler veya defter/önceki çıktı çakışmaları gibi işaretli her `booked` satırı için banka ekstresi ile defter kayıtlarını karşılaştırın; gerçekten eksik olan ödemeleri Luca'ya manuel olarak işleyin. Bu satırlar `Inceleme_Raporu.xlsx` dosyasını açmadan önce fark edilebilmeleri için CLI özetindeki `İnceleme` sayısına dahil edilir ve özet satırı **kalın sarı** ile vurgulanır.

### Pratik Kullanım İpuçları (Kaynaklar & Ön Kurulum)

1. **Tek şirket klasörüne şunları koyun (`1 klasör = 1 şirket`):**
   - **Zorunlu:** Banka ekstreleri (`.xlsx`, `.csv`, `.xls` veya dijital `.pdf`).
   - **Şiddetle önerilen:** Güncel Luca **Mizan** (`.xlsx`) — açık `102.*`, cari, POS, stopaj ve masraf hesapları buradan seçilir.
   - **Önerilen (öğrenme + kaldığı yerden devam):** **e-Defter** Yevmiye (`.xml`/`.zip`), Luca **Yevmiye** (`.xlsx`) veya **`102` Muavin** (`.xlsx`). Ekstreleri elle kırpmanız gerekmez.
   - **Opsiyonel:** `rules/local_rules.toml` (şirkete özel kural ezme ve `[virman].tags`).
2. **LLM (yapay zeka) isterseniz:** Yerel [Ollama](https://ollama.com) kurup öncelik sırasıyla desteklenen modellerden birini indirmeniz yeterli (`gemma4`, `qwen2.5`, `qwen3`, `phi4-mini`, `llama3`). Araç `/api/tags` üzerinden uygun modeli otomatik seçer; kapalıysa yerelde başlatmayı dener veya deterministik modda devam eder. LLM istemiyorsanız hiçbir şey kurmanıza gerek yok (`--no-llm`).
3. **Eski `.xls` ekstreler için:** Linux, Windows 11 veya macOS'ta **LibreOffice** kuruluysa izole geçici dizinde otomatik `.xlsx` formatına dönüştürülür (Windows 11'de `winget install TheDocumentFoundation.LibreOffice`, `soffice.com` otomatik bulunur).
4. **Önerilen çalıştırma sırası:** Önce `uv run bank2luca --dry-run` ile katman dağılımını kontrol edin, ardından `uv run bank2luca` çalıştırın. `output/*_luca_*.xlsx` dosyasını Luca'ya aktarmadan önce `uv run bank2luca verify` ile yapısal/bakiye doğrulaması yapın ve `output/*_inceleme_*.xlsx` içindeki sarı (`EVET`) satırları inceleyin.

### Muhasebe Doğrulama, Gizlilik ve Güncel Kontroller (`v0.6.5` – `v0.6.10`)

- **Bakiye sürekliliği ve satır anomalileri:** CSV/XLSX ekstrelerde kronolojik ve ters kronolojik sıralamayı tanıyan uyarı seviyesinde yürüyen bakiye (`Bakiye`) süreklilik kontrolü yapılır; hatalı tarih/tutar veya hem borç hem alacak içeren satırlar sessizce düşürülmeden raporlanır.
- **Çapraz döviz virman ve TCMB kur koruması:** `TRY ↔ EUR/USD` virman eşleştirmesi simetrik çalışır; aynı gün/tutarlı ters yön (`A → B` ve `B → A`) hareketler mükerrer sayılmaz. Spot ile TCMB arasındaki kur farkları (`0,05 < |ΔTL| ≤ %3`) otomatik kayıt yerine `646`/`656` incelemesi için işaretlenir. TCMB geri arama penceresi `15` gündür (tatil köprüleri dahil); boş XML bültenler önbelleğe alınmaz ve HTTPS/2 MiB sınırı uygulanır.
- **PDF başlık para birimi ve çok sayfalı XLSX:** `Para Birimi: TRY` gibi açık PDF başlıkları satır açıklamasındaki döviz ifadeleriyle ezilmez. Önceki Luca çıktıları, `102` muavin ve yevmiye XLSX dosyalarının tüm sayfaları okunur; 400 satır bölmesinde `AKPOS` gibi çok satırlı fişler asla bölünmez.
- **KVKK / GDPR ve yerel güvenlik:** `data/memory.json`, `data/accounts_cache.json` ve dışa aktarılan JSON dosyaları POSIX sistemlerde `0600` izinleriyle atomik yazılır. Uzak LLM için `https://` ve `--allow-remote-llm` zorunludur; ham banka açıklaması hiçbir zaman gönderilmez (IBAN, e-posta, TR GSM ve `TCKN`/`VKN` maskelenir). `bank2luca forget <desen> [--dry-run]` yerel hafızadan hedefli silme yapar.

### Çoklu Şirket ve Yerel Kurallar (`rules/local_rules.toml`)

Her şirket için ayrı bir çalışma klasörü (`PWD`) kullanın; `data/memory.json`, `data/accounts_cache.json`, `output/` ve opsiyonel `rules/local_rules.toml` dosyaları tamamen klasör bazlı izole edilir. Yerel `rules/local_rules.toml` dosyasında `[virman]` → `tags = ["VRMN"]` ile şirkete özel tam-kelime virman etiketi tanımlayabilir veya aynı `id` ile varsayılan kuralları ezebilirsiniz. Farklı şirkete ait bir ekstre yanlışlıkla aynı klasöre karışırsa otomatik uyarı verilir. Ayrıntılar ve örnek dizin ağacı için [docs/PORTABILITY.md](docs/PORTABILITY.md#6-çoklu-şirket-kullanımı-1-klasör--1-şirket-izolasyonu) bölümüne bakın.

## Mimari Katmanlar (`src/bank2luca/`)

| Modül | Görev |
| --- | --- |
| `assets.py` | `resources.files("bank2luca")` ile gömülü TOML varlıklarını okur |
| `bank_registry.py` | 2026 TCMB 70 bankalık merkezi kayıt defteri (`code`, `IBAN`, alias, soyma) |
| `normalization.py` | Ortak Türkçe unvan/kısaltma genişletme, IBAN, toksik ifade ve hesap soneki çıkarıcıları |
| `text_safety.py` | SQL/e-Defter güvenli metin temizliği, `cp1254` uyumu ve kur korumalı kırpma |
| `safe_xml.py` | DTD/ENTITY engelli güvenli XML ayrıştırma, `max_members` ve 64 MiB/kümülatif bütçeli ZIP okuma |
| `tabular.py` | Tarih, Türkçe `Decimal`, `safe_cell`, CSV (`utf-8-sig`/`cp1254`, `\r\n`/`\r` normalizasyonu + mojibake) ve çok sayfalı XLSX okuma |
| `models.py` | Veri modelleri ve `UNMATCHED_FALLBACK_CODE` (`999.99.999`) |
| `sanitizer.py` | Açıklama ön temizliği, gönderen/alıcı ve karşı taraf çıkarımı, FX detay ve şablonlu etiket |
| `statement_parser.py` | Ekstre CSV/XLSX/PDF ayrıştırma, B/A yön çözümleme, bakiye sürekliliği, anomali uyarıları ve döviz geri-dönüş |
| `virman_rules.py` | Alıcı=gönderici şirket içi `102↔102` virman, TCMB banka kodu ve döviz alım/satım kuralları |
| `virman_index.py` | İki turlu çapraz ekstre/defter virman indeksi, simetrik `TRY ↔ FX`, `646`/`656` fark uyarısı ve yön bazlı mükerrer takibi |
| `reversal_pairs.py` | Aynı tarih/tutar/dövizli ters işlem ve iade çifti ön-elemesi |
| `bank_account_selectors.py` | Masraf, POS, stopaj, faiz ve maaş için mizan tabanlı hesap seçicileri |
| `accounting_rules.py` | Vadeli, kredi, kart, icra, harç, AKPOS ve genel muhasebe kuralları |
| `rules_engine.py` | Rol bazlı TOML kural motoru |
| `chart.py` | Luca Mizan yükleme, yaprak-hesap zorunluluğu, döviz uyumu ve `102.*` / cari eşleştirme |
| `memory.py` | JSON karşı hesap hafızası, token önbelleği, `forget` (KVKK/GDPR), kalıcı `bank_map` ve SHA-256 `ingested_files` takibi |
| `journal_learner.py` | GİB e-Defter XML/ZIP (bellekten) ve çok sayfalı Luca Yevmiye XLSX öğrenimi |
| `booked_ledger.py` | `e-Defter > Yevmiye XLSX > Muavin XLSX` öncelikli, çok sayfalı 1-1 tüketimli defter ön-filtresi |
| `company_identity.py` | Aktif şirket kimliği tespiti ve yabancı şirket ekstresi koruması |
| `auto_discover.py` | Alt klasör keşfi, izole geçici dizinli `.xls` LibreOffice dönüşümü ve profil algılama |
| `pdf_reader.py` | `pdfplumber` koordinat tabanlı dijital PDF okuyucu, başlık para birimi koruması ve yürüyen bakiye kapısı |
| `tcmb.py` | Stdlib TCMB günlük XML kur istemcisi (HTTPS/2 MiB sınırı), 15 günlük tatil geri araması, disk önbelleği ve devre kesici |
| `llm_client.py` | Ollama `/api/tags` keşfi, loopback/`https://` + `--allow-remote-llm`, PII maskeleme, `think: false` ve circuit-breaker |
| `llm_guards.py` | Post-LLM deterministik güvenlik filtreleri (ana hesap, çapraz banka, sıkı cari eşleşme) |
| `luca_writer.py` | 14 sütun (A:N) `MF` fiş yazıcı (400 satır sınırı, döviz/AKPOS) ve `Inceleme_Raporu` |
| `luca_verifier.py` | Üretilen Luca 14 sütunlu (A:N) fiş XLSX dosyalarını salt-okunur doğrular (`verify`) |
| `workspace.py` | Çalışma dizini yolları, POSIX `0600` atomik yazım ve profil yönetimi |
| `pipeline.py` | İki turlu çapraz virman, ters işlem/iade çiftleri, post-LLM güvenlik ve kalite alarmı |
| `cli_render.py` | Rich tablo, özet, keşif, kalite alarmı ve yeni `102` eşleştirme çıktı yardımcıları |
| `cli.py` | Parametresiz PWD akışı, alt komutlar ve genel performans özeti |

## Geliştirme ve Test

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -v --cov=bank2luca --cov-report=term-missing
```

Test paketi **219 test** (`%90` satır kapsamı) içerir; `TRY XLSX`, `EUR XLSX` (önbellekli TCMB), `CP1254` çok satırlı `CRLF CSV`, çok sayfalı `PDF` ve `420` satırlık çok sayfalı `AKPOS` senaryoları için sentetik golden E2E (`auto` → `verify`) testleri çalıştırılır.

Taşınabilirlik ayrıntıları için [docs/PORTABILITY.md](docs/PORTABILITY.md), sürüm geçmişi için [CHANGELOG.md](CHANGELOG.md), katkı rehberi için [CONTRIBUTING.md](CONTRIBUTING.md), güvenlik politikası için [SECURITY.md](SECURITY.md) dosyalarına bakın.

## Lisans

[MIT](LICENSE) — Copyright (c) 2026 Ahmetcan Tekince.
