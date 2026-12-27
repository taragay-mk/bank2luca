# bank2luca

Türkiye bankalarına ait hesap ekstrelerini (CSV / XLSX), **Luca MMP** ile uyumlu **14 sütunlu (A:N) MF mahsup fişi** Excel dosyalarına dönüştüren CLI aracı.

- **Sıfır `pandas` bağımlılığı** — yalnızca `openpyxl`, `httpx`, `rich` ve Python 3.11+ standart kütüphanesi.
- **Katmanlı, taşınabilir mimari** — gömülü TOML varlıkları (`importlib.resources`), `Decimal` Türkçe sayı desteği, `utf-8-sig`/`cp1254` CSV okuyucu ve SHA-256 tabanlı `ingested_files` takibi.
- **Kural + Hafıza + Yevmiye Öğrenme + Opsiyonel Ollama** — GİB e-Defter XML ve Luca Yevmiye XLSX dosyalarından otomatik karşı hesap öğrenimi; eşleşmeyen satırlar için circuit-breaker korumalı yerel LLM önerisi.

## Kurulum

```bash
uv sync
```

## Kullanım

### Parametresiz PWD (Otomatik Keşif) Akışı

Ekstre, hesap planı ve varsa e-Defter XML / Luca Yevmiye XLSX dosyalarının bulunduğu klasörde:

```bash
uv run bank2luca --bank-account 102.01.001
```

Araç sırasıyla:
1. Hesap planını bulup `data/accounts_cache.json` içine önbelleğe alır.
2. Yevmiye/e-Defter dosyalarını tarayıp `data/memory.json` içine karşı hesap eşleşmelerini öğrenir.
3. Banka ekstrelerinin profilini (`standard` / `signed_amount`) algılayıp işler.
4. Her ekstre için `output/` altında 14 sütunlu Luca fişi (sayfa başı en fazla **400 satır**) ve `Inceleme_Raporu` Excel dosyasını üretir.
5. `Inceleme_Raporu` başarıyla yazıldıktan sonra dosyayı `ingested_files` listesine kaydeder.

### Alt Komutlar

```bash
# Tek bir ekstreyi belirli profil ve hesap kodu ile çalıştır
uv run bank2luca run ekstre.csv -p signed_amount -b 102.01.001 -c hesap_plani.xlsx

# Eşleşmeyen satırlar için Ollama desteği ile çalıştır
uv run bank2luca run ekstre.xlsx -b 102.01.001 --llm

# GİB e-Defter XML veya Luca Yevmiye XLSX dosyasından öğren
uv run bank2luca learn yevmiye.xml luca_yevmiye.xlsx

# Özelleştirilebilir yeni banka profili şablonu oluştur
uv run bank2luca profile-init vakifbank --base standard -b 102.01.001

# Hafızayı dışa / içe aktar (birleştir)
uv run bank2luca export hafiza_yedek.json
uv run bank2luca import hafiza_yedek.json
```

## Mimari Katmanlar (`src/bank2luca/`)

| Modül | Görev |
| --- | --- |
| `assets.py` | `resources.files("bank2luca")` ile gömülü TOML varlıklarını okur |
| `tabular.py` | Tarih, Türkçe `Decimal`, `safe_cell`, CSV (`utf-8-sig`/`cp1254`) ve XLSX ham okuma |
| `models.py` | Veri modelleri (`StatementRow`, `AccountInfo`, `Rule`, `VoucherLine`, `PipelineResult`) |
| `sanitizer.py` | Luca SQL güvenli karakter temizleme, kısaltma ve döviz kuru koruma |
| `rules_engine.py` | Öncelikli TOML kural motoru (`default_rules.toml` + `rules/local_rules.toml`) |
| `chart.py` | Hesap planı yükleme, arama, doğrulama ve `accounts_cache.json` önbelleği |
| `memory.py` | JSON karşı hesap hafızası ve SHA-256 tabanlı `ingested_files` takibi |
| `journal_learner.py` | GİB e-Defter XML ve Luca Yevmiye XLSX üzerinden otomatik öğrenme |
| `auto_discover.py` | PWD içi dosya sınıflandırma ve profil (`standard`/`signed_amount`) algılama |
| `llm_client.py` | Ollama `/api/tags` model keşfi, `qwen3` için `think: false`, circuit-breaker fallback |
| `luca_writer.py` | 14 sütun (A:N) `MF` fiş yazıcı (400 satır sınırı) ve `Inceleme_Raporu` |
| `workspace.py` | Çalışma dizini yolları ve profil yönetimi |
| `pipeline.py` | `accounts_cache.json` + rapor sonrası `mark_file_ingested` orkestrasyonu |
| `cli.py` | Parametresiz PWD akışı (`_cmd_auto` / `_run_single_auto_statement`) ve alt komutlar |

## Geliştirme ve Test

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Taşınabilirlik ayrıntıları için [docs/PORTABILITY.md](docs/PORTABILITY.md) dosyasına bakın.
