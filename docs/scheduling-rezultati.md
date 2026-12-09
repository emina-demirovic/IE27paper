# Poređenje scheduling politika na Danilovom Macu

**Najbolji rezultat na kombinovanom skupu dala je CPU politika sa FIFO grupama od 20 i čekanjem na 99% CPU-a.** U prvom paru bila je 3,21 s sporija od FIFO-a, a u drugom 34,26 s brža. Medijana uštede je **+4,76%**. Dva redosleda su premalo da zaključimo da će politika dosledno pobediti FIFO.

## Implementirane politike ukratko

U izveštajima i razgovoru uz naziv politike navodimo njen stabilni broj. Ranije dodeljene oznake, uključujući 12b, važe i za buduća poređenja. K je procenjeno trajanje zadatka, a P je broj niti.

| Politika (broj) | Pravilo dodele |
|---|---|
| **FIFO (01)** | Prvi raspoloživi zadatak po dolasku. |
| **LPT (02)** | Najveće procenjeno trajanje K, uz prednost ranijem zadatku pri izjednačenju. V1, poznat i kao LPT-K. |
| **LPT-KP (03)** | Najveći K među zadacima čije niti P staju u preostali fiksni budžet. V2. |
| **V3.1 (04)** | Najveći K koji staje u budžet prilagođen spoljnom CPU opterećenju. U kodu V31. |
| **V3.1-cap6 (05)** | Isto osnovno pravilo uz najviše šest aktivnih matrica. |
| **V3.1-cap4 (06)** | Isto osnovno pravilo uz najviše četiri aktivne matrice. |
| **FamilyFIFO (07)** | Prati redosled porodica. U matričnom redu daje prednost najdužoj dok su aktivne manje od dve duge matrice. |
| **FamilyFIFOLastLong (08)** | Varijanta porodičnog reda koja daje prednost poslednjoj preostaloj dugoj matrici. |
| **CpuBands (09)** | Bira klasu trajanja prema CPU zoni iz celog reda. |
| **CpuBandsBlock10 (10)** | Bira prema CPU zoni iz FIFO grupe od 10. |
| **CpuBandsBlock20Matrix (11)** | Grupe od 20, bonus od 3 s za dve duge matrične konfiguracije i čekanje od 99% CPU-a. |
| **CpuBandsBlock20Matrix-no-wait (12)** | Iste grupe i bonus. Dozvoljava nove dodele i pri CPU ≥99%. |
| **CpuBandsBlock20MatrixWait999 (12b)** | Iste grupe i bonus. Čeka od 99,9% CPU-a. |
| **CpuBandsBlock30Matrix (13)** | FIFO grupe od 30, matrični bonus i prag od 99%. |
| **CpuBandsBlock60Matrix (14)** | FIFO grupe od 60, matrični bonus i prag od 99%. |
| **MatrixLookahead (15)** | Poredi dva nastavka rasporeda. Trajanje procenjuje prema broju aktivnih matrica pri dodeli. |
| **MatrixProgress (16)** | Pri promeni broja matrica ažurira procenu preostalog rada svih aktivnih zadataka. |
| **FIFOSoft7 (17)** | Od sedme aktivne matrice daje prednost prvom nematričnom zadatku. Ako čekaju samo matrice, dodeljuje prvu. |
| **MatrixPairs4 (18)** | Najviše četiri matrice. Iz reda sortiranog po K naizmenično uzima najdužu i najkraću. Ostale zadatke dodeljuje po opadajućem K uz novo očitavanje CPU-a ispod 100%. |
| **MatrixBalance6 (19)** | Najviše šest aktivnih matrica. Sortira matrice po opadajućem K i svaku dodeljuje najlakšoj grupi sa slobodnim mestom (do šest po grupi). Čim se oslobodi matrično mesto, iz najranije grupe sa zadacima na čekanju bira K najbliži preostalom ciljnom zbiru po slobodnom mestu. Ciljni zbir je šest puta prosečan K matrica. Nematrične zadatke dodaje po K nakon svežeg očitavanja CPU-a ispod 100%. |
| **MatrixElastic7 (20)** | Balansira grupe do sedam matrica po K. Slobodno osnovno mesto odmah popunjava matricom. Za svaku dodatnu dodelu traži novo očitavanje CPU-a ispod 100%. Prvo uzima nematrični zadatak po K, a kada u redu ostanu samo matrice, može da popuni svih deset workera matricama. |
| **MatrixEarly8 (21)** | Osam osnovnih matričnih mesta. Matrice sa najvećim K (zaokružena naviše osmina) pokreće redom na svakoj četvrtoj matričnoj dodeli, počev od prve. Između njih bira ostale matrice iz grupa balansiranih po K. Dodatne dodele traže sveže očitavanje CPU-a ispod 100%. Prednost ima nematrični zadatak ako čeka, a do deset matrica može raditi istovremeno. |
| **MatrixElasticCores (22)** | Pokreće po jednog workera za svako aktivno fizičko jezgro. Do 10 jezgara daje matricama približno 70% osnovnih mesta. Iznad 10 jezgara ostalim zadacima namenjuje 2 mesta plus 1 za svakih punih 8 jezgara, a preostala osnovna mesta daje matricama. Čim više nema matrica na čekanju, ostale zadatke raspoređuje po opadajućem K na sve slobodne workere, uz sveže očitavanje CPU-a ispod 100% za svaku dodelu. |
| **MatrixNextGroup (23)** | Koristi raspodelu workera i CPU uslov iz MatrixElasticCores (22). Pri dodeli matrice poredi taj izbor sa dužom matricom najvećeg K iz neposredno sledeće grupe. Povlači je unapred ako predviđa raniji završetak svih zadataka. Procena ažurira preostali rad kada se promeni broj aktivnih matrica. Za buduće slobodne workere pretpostavlja da CPU uslov dozvoljava dodelu. |
| **MatrixAllGroups (23b)** | Pri matričnoj dodeli razmatra najdužu preostalu matricu iz svake kasnije grupe čiji je K veći od osnovnog izbora. Simulira svaki izbor do kraja i daje prednost kraćem predviđenom ukupnom vremenu. |
| **MatrixCriticalFinish (24)** | Na svakoj dozvoljenoj matričnoj dodeli projektuje raspored iz trenutnog stanja prema MatrixElasticCores (22). Među svim matricama koje čekaju identifikuje onu sa najkasnijim projektovanim završetkom. Upoređuje dve projekcije do kraja serije i pomera tu matricu unapred samo ako se predviđeno ukupno trajanje smanji. Kod izjednačenja zadržava osnovni izbor. |
| **MatrixGateForecast (25)** | Pri poređenju dve projekcije iz MatrixCriticalFinish (24) procenjuje čekanje za svaku buduću dodelu koja zahteva svež CPU uzorak. Tekući zadaci napreduju tokom čekanja. Ako se oslobodi osnovno mesto za matricu, ona može odmah da krene. |
| **MixRollout (33)** | Na svakoj dodeli simulira ostatak serije za 22-ov izbor i za prvi zadatak svake porodice, pa pokreće onaj sa najranijim predviđenim završetkom. Ostale odluke u simulaciji donosi pravilo politike 22 bez CPU uslova. Usporenje po porodici i broju aktivnih matrica uči iz ranijih izvršavanja na istom hostu (`mix-model.json`). Ne čeka na CPU uzorak. |

Za MixRollout (33) pokreni `./run-policy-comparison.command --length-study --policies 01-22-33 --sizes 96 192 --quantiles 15`. Model usporenja se jednom uklapa iz ranijih izvršavanja istog šablona na tom hostu i zamrzava u `mix-model.json` studije. U `pairs.csv` kolona `bound_s` je fluidna LP donja granica, a `*_above_bound_pct` koliko je politika iznad nje. Svaka odluka politike 33 se pri čitanju rezultata proverava nezavisnom Python implementacijom (`mix_model.check_rollout`). Granicu za postojeće studije računa `python3 lower_bound.py DIREKTORIJUM...`, a `python3 mix_simulation.py DIREKTORIJUM...` poredi model sa izmerenim vremenima.

Za proizvoljan podržani manifest koristi `./run-policy-comparison.command --gate-forecast-manifest PUTANJA.json`. Za zagrevanje i sačuvane seedove 1–10 koristi `--gate-forecast-10`. Taj eksperiment koristi zamrznuti prediktor politike 24. U `runs.csv` su vreme i CPU po seedu. Pozitivan `saved_vs_24_s` označava da je politika 25 završila ranije. Prazna vrednost znači da za taj seed nedostaje završeno referentno merenje politike 24.

Procena koristi samo podatke od početka tekućeg izvršavanja. Vreme do sledećeg prolaznog uzorka procenjuje se iz intervala uzorkovanja i udela svežih prolaznih očitavanja u poslednjem prozoru veličine broja logičkih jezgara, uz jedno početno prolazno očitavanje za regularizaciju. Druga procena je srednje trajanje izloženosti čekanju pre poslednjih dodela koje su zahtevale CPU uslov, sa po jednom opservacijom po fizičkom workeru u prozoru. Sabira se samo vreme sa slobodnim workerom tokom kojeg je potrebna uslovna dodela. Dve projekcije koriste veću od te dve procene, bez sabiranja istog čekanja dvaput. Za prvi izbor koristi se interval uzorkovanja.


MatrixCriticalFinish (24) se pokreće sa `./run-policy-comparison.command --critical-manifest PUTANJA.json`. Ulaz je neprazna lista zadataka poznata na početku, u formatu postojećih manifesta, sa jedinstvenim identifikatorima, rednim brojem dolaska od nule, po jednom niti i pozitivnom procenom trajanja K u milisekundama. Za svaku konfiguraciju opciona tabela `DurationByMatrices` daje procenjeno trajanje pri različitom broju drugih aktivnih matrica. Za nedostajuću procenu koristi se K. Projekcija prati preostali rad pri svakoj promeni opterećenja i pretpostavlja da je buduća dodela na slobodnog workera moguća. Pri stvarnoj dodeli ostaje CPU uslov politike 22. Rezultat uključuje trošak odlučivanja raspoređivača.


Za MatrixAllGroups (23b) pokreni `./run-policy-comparison.command --matrix-all-groups-5` za zagrevanje i prvih pet sačuvanih seedova politike 23. Pozitivan `saved_vs_23_s` označava uštedu u sekundama prema njenom ranijem merenju na istom ulazu.

Za MatrixNextGroup (23) pokreni `./run-policy-comparison.command --matrix-next-group-10`. Skripta koristi sačuvane ulaze za zagrevanje i parove 1–10 iz serije od 50. U `runs.csv` pozitivan `saved_vs_22_s` označava uštedu prema prethodnom merenju MatrixElasticCores (22) na istom seedu. Kolone `tail_s`, `cpu_pct`, `tail_cpu_pct` i `promotions` prikazuju završnicu, vremenski ponderisanu zauzetost CPU-a tokom celog izvršavanja i završnice, i broj ranije pokrenutih matrica.


Za MatrixElasticCores (22) pokreni `./run-policy-comparison.command --matrix-elastic-cores-random-six`. Posle zagrevanja slede merenja na šest sačuvanih FIFO (01) redosleda. Kada je broj workera jednak broju iz sačuvane FIFO (01) serije (10), izveštaj uključuje uštedu po seedu.

Za direktno poređenje FIFO (01) i MatrixElasticCores (22) na 50 novih seedova pokreni `./run-policy-comparison.command --fifo-vs-matrix-cores-50`. Obe politike imaju po jednog workera po fizičkom jezgru i po jedno zagrevanje na zajedničkom dodatnom seedu. Za svaki mereni seed obe koriste isti redosled od 120 zadataka i izvršavaju se jedna za drugom. U svakom bloku od dva para svaka politika jednom ide prva. Skripta nasumično bira redosled unutar bloka i čuva plan u `seeds.csv`. Pozitivan `saved_s` u `pairs.csv` označava da je MatrixElasticCores (22) završila ranije.

Za MatrixEarly8 (21) pokreni `./run-policy-comparison.command --matrix-early8` iz `experiments/scheduling_v31_real`. Jedno zagrevanje prethodi šest merenja na ulazu istorijskog FIFO (01) testa. Rezultati su u `expanded-cartpole/matrix-early8-21-6runs/`.

Za MatrixElastic7 (20) koristi `./run-policy-comparison.command --matrix-elastic7`. Jedno zagrevanje prethodi šest merenja. U `expanded-cartpole/matrix-elastic7-20-6runs/runs.csv` kolone `peak_active_matrices` i `matrices_8plus_s` pokazuju najveći broj istovremenih matrica i koliko sekundi je radilo bar osam.

Za MatrixBalance6 (19) koristi `./run-policy-comparison.command --matrix-balance6` iz `experiments/scheduling_v31_real`. Jedno zagrevanje prethodi šest merenja. Rezultati se čuvaju u `expanded-cartpole/matrix-balance6-19-6runs/`.

Politike do broja 18 imaju sačuvana merenja. Za MatrixPairs4 (18) komanda iz direktorijuma `experiments/scheduling_v31_real` je `./run-policy-comparison.command --matrix-pairs4`. Jedno zagrevanje prethodi šest merenja na ulazu istorijskog FIFO (01) testa, sa 120 zadataka, 10 workera i jednom niti po zadatku.

## Test sa Emininim prediktorom

U svakom paru obe politike dobijaju isti redosled od 120 zadataka iz 14 konfiguracija. Skup čine 48 množenja matrica, 48 Random Forest treninga na Wine i 24 Q-learning treninga na CartPole-u. Deset radnika koristi po jednu nit po zadatku (`P = 1`). `B` je budžet niti, a `K` predviđeno trajanje. Ušteda je smanjenje vremena do poslednjeg završenog zadatka.

| Politika i pravilo dodele | B | Par 1 (s) | Par 2 (s) | Medijana uštede prema FIFO-u (01) |
|---|---:|---:|---:|---:|
| V3.1 (04) · najveći K koji staje u budžet prilagođen spoljnom CPU opterećenju | 12 | 279,35 | 301,11 | −9,12% |
| V3.1-cap6 (05) · najviše 6 aktivnih matrica | 12 | 251,76 | 295,63 | −2,46% |
| V3.1-cap4 (06) · najviše 4 aktivne matrice | 12 | 279,62 | 316,63 | −11,81% |
| FamilyFIFO (07) · čuva FIFO redosled porodica i daje prednost dugim matricama dok su aktivne manje od dve duge | 10 | 300,11 | 312,90 | −10,25% |
| CpuBands (09) · bira po CPU zoni iz celog reda | 10 | 292,53 | 309,33 | −10,18% |
| CpuBandsBlock10 (10) · bira iz trenutne FIFO grupe od 10 | 10 | 245,83 | 297,26 | +1,49% |
| CpuBandsBlock20Matrix (11) · grupa od 20, bonus +3 s za dve duge matrice | 10 | 242,48 | 281,05 | **+4,76%** |
| CpuBandsBlock20Matrix-no-wait (12) · ista grupa i bonus, dodela dozvoljena i pri CPU ≥99% | 10 | 251,38 | 296,17 | +0,50% |

FIFO (01) dodeljuje po dolasku. Vremena za parove 1 i 2 bila su **240,52 / 294,90 s** za V3.1 (04), **248,73 / 313,43 s** za FamilyFIFO (07) i **239,27 / 315,32 s** za CpuBands (09). Varijante sa ograničenjem matrica i FIFO grupama koriste sačuvana referentna merenja.

CpuBands (09) koristi prosek četiri CPU očitavanja na 50 ms. Bira duge zadatke ispod 60%, srednje od 60% i kratke od 87,5%. Od 99% čeka, osim kad su svi radnici slobodni. Bez grupa duge matrice su se nagomilale na kraju. Sa grupama od 20 bonus za matrice 1536² i 1600² promenio je **0 od 240 odluka** pri zabeleženim očitavanjima. Uklanjanje čekanja na 99% produžilo je izvršavanje u oba para, za **8,90 s i 15,12 s**.

## Kako smo došli do ovih pravila

- **V1 / LPT (02)** prvo dodeljuje zadatak sa najvećim K. Na simuliranim trajanjima ušteda prema FIFO-u (01) bila je 28,18–28,53%. Sa Emininim predikcijama za Random Forest i matrice medijane su bile +0,54% za 32 kratka zadatka, −5,10% za 120 kratkih i −3,11% za 120 zahtevnijih (po šest parova). Na zahtevnijem skupu LPT (02) je u svih šest parova skratio vreme od poslednje dodele do kraja, ali je samo dvaput prvi završio ceo skup.
- **V2 / LPT-KP (03)** bira najveći K čiji broj BLAS niti staje u fiksni budžet. Na 115 matričnih zadataka sa različitim P uštede prema LPT-K (02) bile su +5,71%, +5,11% i +1,94% za B od 10, 12 i 16.
- **V3.1 (04) / CPU-LPT-KP (03)** smanjuje raspoloživi budžet prema spoljnom opterećenju. Na istom matričnom testu medijane uštede prema fiksnom V2 bile su sledeće (tri para po uslovu).

| B | Bez generatora opterećenja | Stalno opterećenje | Promenljivo opterećenje |
|---:|---:|---:|---:|
| 10 | −8,45% | −17,82% | −11,94% |
| 12 | −7,04% | −1,76% | −2,76% |
| 14 | +6,19% | −3,15% | −0,89% |
| 16 | +1,23% | +0,19% | −0,41% |

## Šta rezultati znače za prediktor

Na primer, za `m1600x900` K je bio 13,46 s, a medijana izvršavanja uz druge zadatke u grupama od 10 bila je 157,2 s i 190,5 s u dva para. Zato sada čuvamo politiku, budžet, CPU i broj aktivnih matrica pri dodeli. Na dva prethodna izvršavanja izdvojena iz učenja, korekcija K pomoću istorije smanjila je srednju apsolutnu grešku sa **15,02 na 2,90 s** i sa **18,23 na 3,67 s**. Tabela politika koristi ranije, izvorne K vrednosti. Učinak korigovanih predikcija na ukupno vreme tek treba izmeriti. [Podaci po zadatku — attempts.csv](../benchmarks/data/attempts.csv)

## Više računara (grana scheduling_4.0)

Politike FIFO (01), 22 i 33 sada izvršava sam koordinator (`src/Coordinator/Scheduling`), za radnike povezane preko IP adrese. Svaki računar ima svoj broj radnika, svoje matrične slotove (pravilo politike 22) i, za politiku 33, svoju krivu usporenja. Politika 22 ovde je pravilo bez CPU kapije, isto ono koje 33 koristi u simulaciji; redosled matrica je uravnotežen po grupama veličine zbira slotova svih računara. Politika 33 simulira ceo klaster i bira kandidata sa najranijim predviđenim krajem. Svaku njenu odluku `lab_study.py` ponovo izračunava u Pythonu (`cluster_model.py`).

Pokretanje: `scripts/lab/README.md`. Prognoza fluidnog modela (Windows kriva, 6 radnika po računaru, prosek četiri redosleda): sa četiri računara i 192 zadatka FIFO 347,5 s, 22 348,0 s, 33 325,2 s, granica 256,4 s. Na više računara rep serije čini veći deo ukupnog vremena, pa je razmak do granice veći nego na jednom računaru.

### Granica sa celim zadacima i koliko je raspored stvarno blizu nje

`cluster_model.lower_bound` sada daje i strožu granicu (`whole_s`): mali mešovito-celobrojni program na istom fluidnom modelu, u kome svaki zadatak ide na tačno jedan računar, a četiri najduža zadatka rade na jednom radniku i usporavaju se uz matrice pored sebe. I dalje važi za svaki stvarni raspored. Pooštrava granicu samo kad ima malo zadataka po računaru (3 računara, 96 zadataka: 151,6 → 166,5 s; 6 računara, 192: 170,9 → 173,6 s); inače je jednaka fluidnoj.

Da bi se videlo da li je razmak do granice gubitak politike ili labavost granice, pretražen je fiksni redosled zadataka u simulaciji (60 s lokalne pretrage, redosled 1000). Najbolji pronađeni raspored je blizu granice, pa je razmak uglavnom gubitak politike:

| Računara | N | Granica | Pretraga | FIFO | 33 |
|---|---|---|---|---|---|
| 1 | 192 | 1025,5 | 1027,2 | 1041,4 | 1045,8* |
| 4 | 192 | 256,4 | 262,5 | 338,9 | 325,2* |
| 4 | 384 | 507,2 | 517,9 | 578,4 | 580,5* |
| 8 | 384 | 253,6 | 269,0 | 359,2 | 327,1* |

\* prosek četiri redosleda iz prognoze.

### Drugačiji skup zadataka (simulacija, 192 zadatka po radu osnovnog skupa)

Napomena: ovo je prva, okvirna verzija skupova (dopuna je drugačije raspoređena, a FIFO je usrednjen na tri druga redosleda). Konačni skupovi B i C u `lab_study.py --mix` daju nešto manje razlike, na primer na 4 računara i 192 zadatka: B 33 −11% prema FIFO-u, C −20%. Za laboratoriju važe brojevi sa stranice „Granice i prognoze rasporeda".

Kod osnovnog skupa 80% rada su matrice, a dve najveće konfiguracije (148k i 183k) traju 150 s i više. Skupovi sa istim ukupnim radom (osim E): B bez te dve konfiguracije, C sa upola manje matrica, D oba, E osnovni plus tri puta više kratkih RF i Q-learning zadataka. Prosek tri redosleda:

| Skup | Računara | Granica | FIFO | 22 | 33 | 33 vs FIFO | 33 iznad granice |
|---|---|---|---|---|---|---|---|
| A osnovni | 4 | 256,4 | 325,7 | 348,0 | 325,2 | 0% | 27% |
| B bez najvećih matrica | 4 | 229,7 | 264,1 | 245,2 | 237,3 | −10% | 3% |
| C upola matrica | 4 | 208,5 | 311,2 | 221,3 | 216,0 | −31% | 4% |
| D oba | 4 | 196,8 | 226,7 | 214,2 | 210,4 | −7% | 7% |
| E više kratkih | 4 | 285,6 | 403,6 | 348,0 | 324,6 | −20% | 14% |
| A osnovni | 8 | 150,6 | 222,6 | 231,4 | 200,0 | −10% | 33% |
| B bez najvećih matrica | 8 | 114,8 | 151,7 | 132,0 | 128,3 | −15% | 12% |
| C upola matrica | 8 | 150,6 | 215,6 | 178,5 | 178,5 | −17% | 19% |
| D oba | 8 | 98,4 | 128,7 | 107,3 | 106,8 | −17% | 9% |
| E više kratkih | 8 | 150,6 | 249,1 | 231,4 | 200,0 | −20% | 33% |
| A osnovni | 1 | 1025,5 | 1067,5 | 1049,3 | 1045,8 | −2% | 2% |
| C upola matrica | 1 | 834,1 | 890,0 | 909,9 | 859,0 | −3% | 3% |

Model usporenja zna samo za broj matrica na računaru: RF i Q-learning se u njemu međusobno ne usporavaju, pa su skupovi sa manje matrica u simulaciji verovatno optimističniji nego u stvarnosti. Pre zaključka treba ih izmeriti.

Skupovi B i C su u `lab_study.py run --mix B|C` (sastav kao gore, ali B se dopunjava i matricama: 253 zadatka na 192, a C 284). Prognoza za te tačne skupove, sa svim brojevima računara, i objašnjenje granica: stranica „Granice i prognoze rasporeda".

### Tačnost K i ponovno treniranje

K u šablonu je kNN predikcija za zadatak koji radi sam (`src/ML/runtime_predictor.py`, 3 suseda), povučena ka medijani izmerenih trajanja iz serija na Macu sa 10 radnika (`attempt_history.py`). Sam kNN na 14 neviđenih konfiguracija greši 23% u medijani (prosek 31%). K zajedno sa krivom usporenja, provereno na Windows serijama koje nisu korišćene za fit (533 serije, 54 912 zadataka): medijana greške po zadatku 8,5%, pristrasnost pojedinih konfiguracija do 21% (velike RF precenjene, male potcenjene). `cluster_model.fit` sada uz krive uči i faktor po konfiguraciji (K_model = K × faktor, 4 naizmenična koraka, medijana odnosa izmereno/predviđeno, bar 10 uzoraka): greška pada na 4,6%, a pristrasnost na ≤ 3%. `lab_study.py fit` upisuje faktore u `fitted-models.json` (`k_factors`), a 33 i 34 dobijaju ispravljen K (`--no-k-factors` ih isključuje).

### Politika 34: plan unapred

`lab_study.py` pre serije politike 34 lokalnom pretragom (`cluster_model.plan_order`, `--plan-seconds`, podrazumevano 10 s) traži redosled cele serije u fluidnom simulatoru, počevši od boljeg od redosleda dolaska i „najduži prvo", i predaje seriju koordinatoru kao FIFO u tom redosledu. Koordinator obilazi slobodne radnike po WorkerId (`<računar>-wNN`), pa je i raspodela po računarima ona koju simulator pretpostavlja; u lokalnom testu zadaci su krenuli tačno redom iz plana. Simulacija (Windows kriva, 192 zadatka): skup A na 4 računara 34 262,5 s, 33 325,2 s, FIFO 347,5 s; sa skupovima B i C 34 je otprilike jednaka 33. Uz slučajnu grešku trajanja ±10% 34 na 4 računara ide na 287,4 s (33 na 334,7 s); na 6–8 računara sa skupom A prednost 34 uz šum nestaje. Ponovo treniran K politici 34 donosi do 22 s, a politici 33 1–2 s.
