# EE471 Load Flow Tool

Newton-Raphson yük akışı aracı (EE471 Power System Analysis I, 2026 Güz dönem projesi).
Sürüm: **v9 (0.9.0)**

## Hızlı başlangıç

`EE471_LoadFlow_v9.exe` dosyasını indirip çift tıklayın (Windows 11; Python gerekmez). **Open case** ile
`cases/ieee14.json` dosyasını açın ve **SOLVE**'a basın. Beklenen kayıp: 13.3933 MW / 30.1224 MVAr.

## Kaynak koddan çalıştırma

Klasörün içinde bir terminal açın (VS Code: Terminal sekmesi):

```
C:\Python313\python.exe -m pip install -r requirements.txt
C:\Python313\python.exe loadflow_app.py                     # arayüz
C:\Python313\python.exe loadflow_core.py cases\ieee14.json  # arayüzsüz: doğrulama, Y-bus kontrolü, çözüm
C:\Python313\python.exe loadflow_core.py --test cases\ieee300.json   # test: sonuç, dosyadaki referans çözümle aynı mı?
```

## Windows .exe

`build_exe.bat` dosyasına çift tıklayın. PyInstaller yoksa kendisi kurar, sonra
`dist\EE471_LoadFlow.exe` dosyasını üretir (repodaki `EE471_LoadFlow_v9.exe` bunun yeniden adlandırılmış halidir). `build\` klasörü ve `.spec` dosyası
geçicidir; GitHub'a yüklenmez. Yeni sürümde aynı dosyaya tekrar çift tıklayın.

## Analysis sekmesi (v8)

- **Load multiplier:** bütün yükleri (P ve Q) açılan dosyadaki değerlerin katına getirir. Birikmez;
  1.0 yazınca ilk hale döner. P < 0 olan yükler (üretim) büyütülmez.
- **Critical points:** hat, trafo, generatör ve slack'in limitine göre yüklenmesi (%) ve baraların
  gerilim limitine kalan payı. Kırmızı = ihlal, turuncu = limite yakın (yüklenme ≥ %80 ya da pay < 0.01 pu).
- **Load sweep (P-V):** yükü çözüm kalmayana kadar artırır; P-V eğrisinin kararlı kolunu çizer, limitlerin
  ilk aşıldığı yerleri listeler. Alt kolu çizmez (bunun için continuation power flow gerekir).
- **N-1 contingency:** her hat, trafo ve generatörü sırayla açar; yalnız baz durumda olmayan ihlalleri sayar.
- **Save scenario** (üst şerit): vakanın yanındaki `scenarios/<ad>/` klasörüne JSON, sonuç CSV'leri ve değişiklik
  listesini yazar; `scenarios/scenarios.csv` dosyasına senaryo başına bir satır ekler.

Tarama ve N-1 vakanın kopyasında çalışır; açık vaka değişmez. Üstteki çözücü ayarları (Q limitleri dahil) kullanılır.

## Modelleme varsayımları

- Enerjisiz ada: içinde devrede ExternalGrid olmayan bağlantılı bara grubu. Baraları,
  yükleri, generatörleri ve şöntleri hesaptan çıkar; |V| = 0 gösterilir.
- PV'ye çevrilen ExternalGrid: P = 0 (formatta ExternalGrid için P ayar değeri yok),
  Q limiti uygulanmaz.
- Q limitleri: tek yönlü PV → PQ; bütün ihlaller aynı geçişte çevrilir, ihlal kalmayana
  kadar tekrar çözülür. Slack ve PV'ye çevrilen ExternalGrid'lere uygulanmaz.
- Matrisler seyrek (scipy.sparse) saklanır ve çözülür (v7): Y-bus CSR, Jacobian'ın H, N, M,
  L blokları yalnız Y'nin sıfır olmayan konumlarında hesaplanır, J Δx = f seyrek LU
  (SuperLU, `scipy.sparse.linalg.splu`) ile çözülür.

## Dosyalar

- `loadflow_core.py` — veri modeli, JSON okuma/yazma, doğrulama, Y-bus, Newton-Raphson, sonuçlar (tkinter kullanmaz)
- `loadflow_analysis.py` — analizler: kritik noktalar, yük taraması, N-1, senaryo kaydı (tkinter kullanmaz)
- `loadflow_app.py` — Tkinter arayüzü ve programın giriş noktası
- `build_exe.bat` — Windows .exe derleme
- `cases/` — örnek vakalar (IEEE 14/30/57/118/300)
- `EE471_LoadFlow_v9.exe` — derlenmiş Windows programı
- `requirements.txt` — gerekli Python paketleri (numpy, scipy)
- `EE471_AI_Kullanim_Beyanifinal.pdf` — AI kullanım beyanı

## Sürümler

- **v1 (0.1.0)** — veri modeli, JSON okuma/yazma, doğrulama, arayüz (ekle/düzenle/sil),
  pu modeli ve Y-bus, Newton-Raphson, dal akışları, toplam kayıplar
- **v2 (0.2.0)** — Results sekmesi: özet, bara ve dal sonuç tabloları
- **v3 (0.3.0)** — generatör Q limit kontrolü ("Q limits (fail if violated)"), tek yöntem
  etiketi, boş vaka mesajı, tanınmayan bölüm uyarısı, "-0.000" düzeltmesi, build_exe.bat
- **v4 (0.4.0)** — test kısmı sadeleştirildi: tek test, verilen vakayı çözüp dosyadaki referans
  çözümle (|V|, açı, toplam kayıplar) karşılaştırır; demo vaka ve diğer testler kaldırıldı
- **v5 (0.5.0)** — ilk değerlendirmedeki geri bildirimler:
  - Topoloji işleme: hat/trafo açılınca ya da bara devre dışı bırakılınca, hiçbir
    ExternalGrid'e bağlı olmayan baralar enerjisiz kabul edilir, kalan şebeke çözülür;
    enerjisiz baralar ve karşılanmayan yük Messages'ta ve sonuç tablosunda gösterilir
  - Birden fazla ExternalGrid: her adada `max_p_mw` değeri en büyük olan slack olur,
    aynı adadaki diğerleri PV'ye çevrilir (P = 0, |V| = vm_pu, Q limiti yok)
  - "Enforce Q limits (PV→PQ)": Q limitini aşan PV baralar PQ'ya çevrilir (Q = limit,
    tek yönlü); "PV'ye dönebilir" bilgi notu; Type sütununda "pq (Qmax)" / "pq (Qmin)"
- **v6 (0.6.0)** — görünüm: renkli tema (seçili sekme lacivert, SOLVE yeşil), Messages
  sekmesinde renkli satırlar (NOT CONVERGED kırmızı zemin, enerjisiz baralar turuncu,
  Q limitleri mor, slack seçimi mavi), bölümler arasında boş satır, çözüm süresi
  ("Solve time"), durum çubuğu yeşil/kırmızı
- **v7 (0.7.0)** — seyrek (sparse) çözüm ve CSV:
  - Y-bus ve Jacobian scipy.sparse ile seyrek; çözüm seyrek LU (scipy artık gerekli).
    Sonuçlar ve iterasyon sayıları v6 ile aynı; 3000 baralı vakada 14.6 s → 0.12 s
  - File → Export results (CSV): `<ad>_buses.csv`, `<ad>_branches.csv`, `<ad>_summary.txt`
    (standart CSV, tam hassasiyet; yakınsamamış / güncel olmayan sonuç özet dosyasında işaretli)
  - Export Y-bus artık yalnız sıfır olmayan elemanları yazar (`row_bus, col_bus, G_pu, B_pu`)
- **v8 (0.8.0)** — final vaka çalışması için analiz araçları:
  - Yeni **Analysis** sekmesi ve `loadflow_analysis.py` (yukarıda); Save scenario
  - Yakınsamama teşhisi: tablolar dağılan son iterasyonu göstermez. Q limitleri uygulanırken önceki geçiş
    yakınsadıysa o çözüm gösterilir, yoksa tablolar boş kalır; sorunlu ve en düşük gerilimli baralar yazılır
  - Düzeltme: yeni şönt ve trafonun anma gerilimi bağlandığı baradan alınır (v7'de sabit 154 kV kaldığı için
    düşük gerilim barasına eklenen kondansatör etkisiz kalıyordu); büyük uyuşmazlıkta Validate uyarır
  - Generatör ve slack P limitleri ile slack Q limiti raporlanır (çözümde uygulanmaz)
  - Save, açılan dosyanın üzerine ilk kez yazmadan önce sorar
- **v9 (0.9.0)** — v8 testlerinde bulunan hata: çözüm yokken Critical points tablosu (ve kaydedilen senaryonun
  `_critical.csv` dosyası) generatörler için anlamsız sayılar gösteriyordu; artık boş. Küçük görünüm düzeltmeleri.
