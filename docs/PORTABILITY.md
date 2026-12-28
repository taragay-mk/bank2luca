# Taşınabilirlik Notları (Portability)

`bank2luca`, Linux, macOS ve Windows 11 üzerinde harici C/sistem bağımlılığı ve `pandas` olmadan çalışacak şekilde tasarlanmıştır.

## 1. Python ve Paket Yönetimi

- Minimum sürüm: **Python 3.11+** (standart kütüphane `tomllib` ve `importlib.resources.files` kullanılır).
- Önerilen kurulum aracı: **`uv`**.

```bash
# Linux / macOS
uv sync
uv run bank2luca --version

# Windows 11 (PowerShell)
uv sync
uv run bank2luca --version
```

## 2. Gömülü Varlıklar (Assets)

Varsayılan kurallar ve banka profilleri paket içinde tutulur ve `[tool.setuptools.package-data]` ile dağıtılır:

- `src/bank2luca/assets/rules/default_rules.toml`
- `src/bank2luca/assets/tcmb_banks.toml`
- `src/bank2luca/assets/profiles/akbank_csv.toml`
- `src/bank2luca/assets/profiles/akpos_csv.toml`
- `src/bank2luca/assets/profiles/garanti_xlsx.toml`
- `src/bank2luca/assets/profiles/isbank_xlsx.toml`
- `src/bank2luca/assets/profiles/pdf_digital.toml`
- `src/bank2luca/assets/profiles/qnb_xlsx.toml`
- `src/bank2luca/assets/profiles/signed_amount.toml`
- `src/bank2luca/assets/profiles/standard.toml`
- `src/bank2luca/assets/profiles/vakifbank_xlsx.toml`

`assets.py`, bu dosyaları disk yolu varsayımı olmadan `importlib.resources.files("bank2luca")` ile okur. Böylece wheel kurulumu, editable kurulum veya zip-import ortamlarında aynı şekilde çalışır.

## 3. Dosya Kodlaması ve Sayı Biçimi

- CSV okuma `tabular.py` içinde önce `utf-8-sig`, ardından `cp1254` (Windows-1254 Türkçe ANSI) kodlamasını dener.
- Ayırıcı (`;`, `,`, `\t`) ilk satırlardan otomatik tespit edilir.
- Tutar ayrıştırma `float` yerine `Decimal` kullanır (`1.234,56`, `-850,00`, `(100,00)` biçimleri desteklenir).
- XLSX dosyaları `openpyxl` ile okunur ve yazılır; `pandas` bağımlılığı yoktur.
- Excel çıktılarındaki tüm serbest metin hücreleri `safe_cell()` ile formül enjeksiyonuna (`=`, `+`, `-`, `@`, `\t`, `\r`) karşı korunur.

## 4. Çevrimdışı Çalışma ve Ollama (Opsiyonel)

- Ollama yerelde kuruluysa veya çalışıyorsa otomatik kullanılır; tamamen offline çalıştırmak için `--no-llm` (ve `--no-tcmb`) bayraklarını kullanın.
- `httpx` ile `http://127.0.0.1:11434/api/tags` üzerinden yerel model otomatik keşfedilir.
- `qwen3` ailesi modellerde gereksiz düşünme süresini ve yanıt gürültüsünü azaltmak için `"think": false` gönderilir.
- Ollama kapalıysa veya ardışık hata verirse circuit-breaker devreye girer ve işlem `unmatched` fallback ile kesintisiz tamamlanır.

## 5. Hafıza Taşıma (`export` / `import`)

`data/memory.json` dosyası JSON biçimindedir ve işletim sisteminden bağımsızdır:

```bash
bank2luca export backup_memory.json
bank2luca import backup_memory.json
```

`ingested_files` kayıtları dosya yolu yerine **SHA-256 içerik özeti** ile tutulur; bu nedenle klasörü Windows'tan Linux'a taşıdığınızda aynı ekstre yeniden işlenmez.

## 6. Çoklu Şirket Kullanımı (1 Klasör = 1 Şirket İzolasyonu)

`bank2luca` tüm durumunu geçerli çalışma klasörü (`PWD`) altında tutar; küresel bir veritabanı veya kullanıcı geneli ortak hafıza kullanmaz. Bu nedenle **her şirket için ayrı bir klasör** açın ve komutu o klasör içinden çalıştırın:

- `data/memory.json` — yalnızca o şirketin öğrenilmiş karşı hesap ve `bank_map` hafızası
- `data/accounts_cache.json` — yalnızca o şirketin mizan / hesap planı önbelleği
- `output/` — yalnızca o şirket için üretilen Luca fişi ve inceleme raporları
- `rules/local_rules.toml` *(opsiyonel)* — yalnızca o şirkete özel virman etiketleri ve kural ezmeleri

### Örnek Çoklu Şirket Dizin Yapısı

```text
calisma_alani/
├── sirket_a/
│   ├── mizan.xlsx
│   ├── ekstreler/
│   │   ├── banka_1_try.xlsx
│   │   └── banka_2_usd.pdf
│   ├── rules/
│   │   └── local_rules.toml      # yalnızca sirket_a için geçerli
│   ├── data/
│   │   ├── accounts_cache.json
│   │   └── memory.json
│   └── output/
└── sirket_b/
    ├── mizan.xlsx
    ├── yevmiye_edefter.zip
    ├── banka_1_try.csv
    ├── data/
    │   ├── accounts_cache.json
    │   └── memory.json
    └── output/
```

### Örnek `rules/local_rules.toml` (Sentetik)

```toml
# Şirkete özel şirket içi virman etiketleri (tam kelime eşleşmesiyle)
[virman]
tags = ["VRMN", "AKTARIMKODU"]

# Varsayılan kuralı aynı `id` ile şirkete özel sabit hesap koduna ezme
[[rules]]
id = "bsmv_komisyon"
name = "Banka Masraf ve Komisyonu"
priority = 10
direction = "out"
keywords = ["bsmv", "komisyon", "eft ucreti", "havale ucreti"]
account_code = "770.XX.001"
confidence = 0.95
review_required = false
```

### Yabancı Şirket Ekstresi Koruması

`company_identity.py`, aktif klasördeki e-Defter / Yevmiye / Mizan (veya ekstre çoğunluğu) üzerinden aktif şirketi otomatik tespit eder. Yanlışlıkla farklı bir şirkete ait ekstre aynı klasöre karışırsa `bank2luca` **otomatik uyarı verir** ve etkileşimli modda durdurma/yoksayma seçeneği sunar (`--dry-run` veya etkileşimsiz modda o dosya otomatik atlanır).
