# ai-llm-api-proxy

Proxy OpenAI-compatibile da mettere davanti a **llama.cpp** (`llama-server`). Qualunque client
lo chiami (Open WebUI, app, script), il proxy:

- usa **solo il proprio system prompt**: quelli inviati dal client vengono rimossi;
- **espone i tool di un server MCP** e li **esegue lato proxy**, ripetendo i giri di tool finché
  il modello dà la risposta finale;
- fa **streaming reale** token per token, anche tra un giro di tool e l'altro;
- inoltra le **statistiche di llama.cpp** (`usage`, `timings`: token, tempi, velocità,
  `prompt_progress`), sommate su tutti i giri di tool della risposta;
- di default al client arriva solo il testo della risposta (campo `content`). Si possono attivare
  **singolarmente** il ragionamento (`THINKING_MARKDOWN`, nel campo standard `reasoning_content` o come
  `<think>` separati con `SPLIT_THINKING`), il box nativo dei tool di Open WebUI (`TOOLS_MARKDOWN`), la barra
  degli aggiornamenti live di Open WebUI (`LIVE_MARKDOWN`), gli annunci dei tool con
  **frasi naturali** pensate per le conversazioni vocali (`TOOL_ANNOUNCEMENTS`) e le **frasi di
  attesa** (`PROGRESS_PHRASES`);
- può presentare il modello ai client con un nome scelto (`MODEL_NAME`) ed eroga anche
  l'**interfaccia web di llama.cpp**, che così usa tutte le funzioni del proxy;
- riconosce le **richieste di servizio di Open WebUI** (titolo, tag, domande suggerite...) e le inoltra
  al motore senza tool, history né ragionamento;
- **compatta la memoria** quando il prompt si avvicina al contesto massimo, facendo riassumere
  i messaggi più vecchi allo stesso modello (`compact_tool.py`). Espone anche il tool
  `compact_memory`, che il modello può chiamare di sua iniziativa, e `context_status`, che restituisce
  lo stato attuale del contesto;
- espone il tool `reasoning_effort` («Livello ragionamento»), che mostra o cambia il **livello di
  ragionamento della sola chat in corso**;
- salva ogni conversazione nel **database history** (messaggi, ragionamenti, tool call e risultati):
  quando il client la riprende, il modello ritrova l'intero scambio, come senza proxy;
- con `PROXY_API_KEYS` accetta solo client con una **API key** valida.

```
Client  →  proxy :8081  →  llama.cpp :8080
              │
              └──→  server MCP (streamable HTTP o SSE)
```

## Requisiti

- `llama-server` avviato con `--jinja` e un modello che supporti il tool calling
  (es. Qwen 2.5/3, Llama 3.1+, Mistral).
- Python 3.10+ (Debian 12/13 vanno bene).
- Server MCP raggiungibile via HTTP (streamable HTTP o SSE). Per un server solo stdio,
  mettici davanti un bridge come `mcp-proxy`.

## Documentazione

| Documento | Contenuto |
|---|---|
| [docs/PROXMOX.md](docs/PROXMOX.md) | creazione del container LXC (community script), risorse, installazione, primo avvio, aggiornamenti |
| [docs/NGINX.md](docs/NGINX.md) | esposizione su internet: nginx + Let's Encrypt, Nginx Proxy Manager, API key, firewall, alternative VPN |
| [docs/MILESTONES.md](docs/MILESTONES.md) | attività svolte e prossimi passi |

## Avvio rapido

```bash
git clone https://github.com/andreadegiovine/ai-llm-api-proxy /opt/llm-proxy && cd /opt/llm-proxy
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env && cp system_prompt.example.txt system_prompt.txt
nano .env                 # almeno LLAMA_URL, MCP_URL, MCP_TRANSPORT
venv/bin/python proxy.py  # ascolta su PROXY_HOST:PROXY_PORT (default 0.0.0.0:8081)
```

Per l'installazione come servizio systemd segui [docs/PROXMOX.md](docs/PROXMOX.md).
Nei client usa `http://IP_PROXY:8081/v1` come endpoint OpenAI.

## Aggiornamento

Da root, nel container del proxy. `.env` e `system_prompt.txt` sono esclusi da git, quindi
l'aggiornamento non li tocca.

1. Scarica il codice nuovo:

   ```bash
   cd /opt/llm-proxy && git pull
   ```

2. Aggiorna le dipendenze Python (se `requirements.txt` non è cambiato non fa nulla):

   ```bash
   /opt/llm-proxy/venv/bin/pip install -r /opt/llm-proxy/requirements.txt
   ```

3. Controlla se sono state aggiunte variabili a `.env.example`. Le righe con `<` sono variabili
   nuove: copiale in `.env` se vuoi cambiarne il valore di default, altrimenti puoi ignorarle.

   ```bash
   diff <(grep -o '^[A-Z_]*=' /opt/llm-proxy/.env.example) <(grep -o '^[A-Z_]*=' /opt/llm-proxy/.env)
   ```

4. Solo se il `git pull` ha modificato `deploy/llm-proxy.service`, reinstalla il servizio:

   ```bash
   cp /opt/llm-proxy/deploy/llm-proxy.service /etc/systemd/system/ && systemctl daemon-reload
   ```

5. Riavvia il servizio e controlla il log (devono comparire la connessione al server MCP e l'elenco dei tool):

   ```bash
   systemctl restart llm-proxy && journalctl -u llm-proxy -n 30 --no-pager
   ```

Per gli aggiornamenti di routine, i passi 1, 2 e 5 in un solo comando:

```bash
cd /opt/llm-proxy && git pull && venv/bin/pip install -r requirements.txt && systemctl restart llm-proxy
```

Se le tue variabili sono nel servizio systemd (vedi
[Variabili fisse nel servizio systemd](#variabili-fisse-nel-servizio-systemd)), puoi copiare a ogni
aggiornamento il nuovo `.env.example` in `.env`, così hai sempre tutte le variabili nuove con il loro
default, e reinstallare il servizio senza perdere la configurazione:

```bash
cd /opt/llm-proxy && git pull && venv/bin/pip install -r requirements.txt && cp .env.example .env
```

```bash
cp /opt/llm-proxy/deploy/llm-proxy.service /etc/systemd/system/ && systemctl daemon-reload && systemctl restart llm-proxy
```

Non copiare `.env.example` in `.env` se la tua configurazione è ancora in `.env`: la perderesti.

Se `git pull` si rifiuta di procedere perché ci sono modifiche locali a file della repo, guarda
quali sono con `git status`. Per scartarle e tornare alla versione della repo usa
`git checkout -- <file>`. La configurazione va solo in `.env` e `system_prompt.txt`.

## Configurazione

Tutta la configurazione è nel file `.env` della cartella del proxy. Ogni variabile è descritta in
[`.env.example`](.env.example). All'avvio ogni valore viene controllato: se uno non è valido (es. un
numero scritto male) il proxy non parte e il log dice quale variabile correggere. `LLAMA_URL` è
obbligatoria; `MCP_URL` vuoto significa nessun server MCP. `.env`, `system_prompt.txt` e `progress_phrases.json` sono esclusi da git,
quindi un `git pull` non sovrascrive la configurazione locale.

| File | Ruolo |
|---|---|
| `proxy.py` | proxy, streaming, tool MCP, API key |
| `config.py` | lettura e controllo della configurazione (variabili da `.env` o dall'ambiente) |
| `history.py` | database history delle conversazioni |
| `compact_tool.py` | compattazione della memoria e tool `compact_memory` |
| `file_refs.py` | file aperti dai tool sostituiti dal loro percorso |
| `progress.py` | frasi di attesa durante ragionamenti e tool lunghi |
| `streams.py` | ripresa degli stream interrotti (protocollo dell'interfaccia web di llama.cpp) |
| `progress_phrases.example.json` | frasi di attesa di default, da copiare in `progress_phrases.json` per personalizzarle |
| `.env.example` | modello della configurazione, da copiare in `.env` |
| `system_prompt.example.txt` | modello del system prompt, da copiare in `system_prompt.txt` |
| `deploy/llm-proxy.service` | servizio systemd |
| `deploy/nginx-llm-proxy.conf` | configurazione nginx per l'esposizione su internet |
| `tests/` | test automatici: finto motore d'inferenza, server MCP di prova, test del proxy (vedi [Test](#test)) |

Le variabili impostate da systemd hanno la precedenza su quelle di `.env`: per non doverle
reinserire dopo ogni aggiornamento, conviene metterle nel servizio (vedi sotto).

### Variabili fisse nel servizio systemd

Le variabili che hai personalizzato (indirizzi di llama.cpp e MCP, API key, opzioni come
`TOOLS_MARKDOWN`) conviene metterle in `/etc/llm-proxy/llm-proxy.env`, fuori dalla repo. Il servizio
della repo lo carica (`EnvironmentFile=-/etc/llm-proxy/llm-proxy.env`; il `-` lo rende facoltativo) e le
sue variabili hanno la precedenza su `.env`. Così `.env` può essere sostituito a ogni aggiornamento con
`.env.example` senza perdere la configurazione.

1. Crea il file con le variabili, nello stesso formato di `.env`:

   ```bash
   mkdir -p /etc/llm-proxy && nano /etc/llm-proxy/llm-proxy.env
   ```

   Esempio:

   ```ini
   LLAMA_URL=http://192.168.1.10:8080
   LLAMA_API_KEY=
   MCP_URL=http://192.168.1.11:8000/mcp
   MCP_TRANSPORT=http
   PROXY_API_KEYS=chiave-openwebui,chiave-telefono
   THINKING_MARKDOWN=true
   TOOLS_MARKDOWN=true
   LIVE_MARKDOWN=true
   ```

2. Rendilo leggibile solo da root (systemd lo legge prima di avviare il servizio con l'utente
   `llmproxy`):

   ```bash
   chmod 600 /etc/llm-proxy/llm-proxy.env
   ```

3. Installa (o reinstalla) il servizio della repo, che carica il file, e riavvialo:

   ```bash
   cp /opt/llm-proxy/deploy/llm-proxy.service /etc/systemd/system/ && systemctl daemon-reload && systemctl restart llm-proxy
   ```

4. Verifica che il processo abbia ricevuto le variabili:

   ```bash
   tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value llm-proxy)/environ | grep -E "LLAMA|MCP|SEND_CHAT|HISTORY"
   ```

Note:

- non mettere `HISTORY_DB` in questo file: la imposta già il servizio
  (`/var/lib/llm-proxy/history.db`), e un valore in `EnvironmentFile` avrebbe la precedenza;
- le variabili aggiunte nelle versioni future arrivano con il loro default dal nuovo `.env`: per
  cambiarne una, aggiungila a `/etc/llm-proxy/llm-proxy.env`, non a `.env`;
- dopo ogni modifica di `/etc/llm-proxy/llm-proxy.env` serve `systemctl restart llm-proxy`;
- se in passato hai creato il drop-in `/etc/systemd/system/llm-proxy.service.d/override.conf` per caricare
  lo stesso file, ora non serve più: lasciarlo non fa danni (il file viene letto due volte), oppure
  rimuovilo con `rm /etc/systemd/system/llm-proxy.service.d/override.conf && systemctl daemon-reload`.

## Cronologia delle conversazioni (database history)

I client conservano solo il testo visibile delle risposte: tool call, risultati e ragionamenti
restano al proxy. Senza di loro il modello, nei turni successivi, vede risposte che annunciano
un'azione ("Scarico l'immagine e la invio subito:") senza la chiamata al tool, e tende a imitarle.
Per questo il proxy salva ogni conversazione nel database `history` (SQLite):

- ogni nuova conversazione riceve un **UUID**; il database contiene l'intero scambio in ordine:
  messaggi utente, risposte, ragionamenti, tool call, risultati dei tool, immagini e audio dei tool;
- quando il client riprende la conversazione, il proxy la riconosce e ricostruisce i messaggi per
  llama.cpp: **system prompt**, poi i **messaggi letti dal database**, poi il nuovo messaggio. Le
  risposte dell'assistente si prendono sempre dal database, mai dal client: anche se il client le rimanda
  modificate (o senza annunci, box e ragionamenti), il modello ritrova lo scambio originale;
- se c'è stata una **compattazione**, il riassunto è salvato come messaggio: alla ripresa viene messo
  subito dopo il system prompt al posto dei messaggi che riassume, seguito dai messaggi recenti;
- **rigenerazione o modifica** di un messaggio nel client: i messaggi fino al punto in cui la
  conversazione diverge vengono copiati su una nuova conversazione (nuovo UUID), e il ramo originale
  resta intatto. L'**ID della conversazione** scritto nel system prompt per i tool resta però quello della
  conversazione d'origine: i tool che lo usano (es. la cartella di lavoro del server MCP) ritrovano i
  file anche dopo un Rigenera;
- **richieste contemporanee** sulla stessa conversazione (es. Rigenera mentre la risposta è ancora in
  corso): i numeri dei messaggi vengono assegnati al salvataggio, e se un'altra richiesta ha già salvato
  lo stesso turno questo diventa un ramo, invece di andare perso;
- le conversazioni non usate da più di `HISTORY_RETENTION_DAYS` giorni vengono eliminate all'avvio e
  poi ogni `HISTORY_PURGE_HOURS` ore, recuperando lo spazio del database;
- se il client si disconnette a metà risposta, viene salvato quanto fatto fino a quel momento, compreso
  il testo già inviato.

**Come viene riconosciuta la conversazione.** Dai **messaggi dell'utente**: il proxy non li modifica
mai e il client li rimanda identici. Il turno N è identificato dalla sequenza dei primi N messaggi
dell'utente. Se il client invia anche l'id della chat (`HISTORY_CHAT_ID_HEADER`, default
`X-OpenWebUI-Chat-Id`) la ricerca è limitata a quella chat: è il modo più preciso, e Open WebUI lo invia
se nella sua configurazione è impostato `ENABLE_FORWARD_USER_INFO_HEADERS=true`. L'interfaccia web di
llama.cpp invia sempre `X-Conversation-Id`, usato allo stesso modo. Con i client che non inviano nessun id
(es. l'interfaccia di strata, che conserva le chat solo nel browser) una conversazione trovata dai soli
messaggi dell'utente vale solo se coincide anche l'**ultima risposta** che il client rimanda: due chat che
iniziano allo stesso modo (es. «ciao») hanno risposte diverse e restano separate. Con l'id della chat,
se i messaggi utente non coincidono (es. il client ha arricchito un messaggio con documenti o risultati
di ricerca solo in quella richiesta), il proxy riprende la conversazione della chat con lo stesso numero
di messaggi utente e lo segnala nel log come `WARNING`. Una chat mai vista dal proxy (es. precedente al
database) viene registrata con i messaggi inviati dal client e, dal turno successivo, è completa.

Con le funzioni del proxy attive **i tool inviati dal client vengono scartati** (es. i tool integrati di
Open WebUI): il modello vede solo i tool del server MCP, e la history vale per tutte le richieste.
Il database si configura con `ENABLE_HISTORY`, `HISTORY_DB` e `HISTORY_RETENTION_DAYS` (le conversazioni
non usate da più giorni vengono eliminate all'avvio). Con il servizio systemd della repo il file è
`/var/lib/llm-proxy/history.db`. I database delle versioni precedenti vengono aggiornati all'avvio.

### Risultati dei tool

I risultati dei tool arrivano al modello **interi** finché entrano nel contesto, e restano nella
cronologia. Ogni tipo di contenuto restituito da un tool MCP arriva al modello così:

| Contenuto | Come arriva al modello |
|---|---|
| testo | nel risultato del tool |
| immagine | in un messaggio subito dopo i risultati dei tool, come fa Open WebUI; nel risultato compare `[immagine 1]`, `[immagine 2]`… |
| audio (wav, mp3) | nello stesso messaggio, come audio (`input_audio`); nel risultato compare `[audio 1]`, `[audio 2]`… |
| risorsa incorporata di testo (JSON, CSV, Markdown…) | il suo testo nel risultato, preceduto dall'indirizzo della risorsa |
| risorsa incorporata binaria | immagini e audio come sopra; i file di testo codificati vengono decodificati |
| collegamento a una risorsa | nome, indirizzo, tipo, dimensione e descrizione nel risultato |

La numerazione di immagini e audio è unica per tutti i tool dello stesso giro, nell'ordine in cui
compaiono nei risultati.

**File aperti sostituiti dal loro percorso.** I file aperti dai tool (testi, pagine, immagini)
occupano contesto a ogni giro. Per questo, **durante la compattazione**, il proxy tiene interi solo gli
ultimi `FILE_KEEP_LAST` file aperti (default 3); i precedenti diventano il loro percorso, e il modello li
riapre se gli servono di nuovo:

```
[Contenuto di src/app.py tolto per risparmiare contesto: se ti serve di nuovo, riaprilo ripetendo la chiamata file_leggi.]
[immagine 1: screenshot/screenshot_….png, tolta per risparmiare contesto: se ti serve di nuovo, riaprila dal percorso]
```

- **Quali tool aprono file:** quelli che il server MCP marca in sola lettura (`readOnlyHint`) e che hanno
  un argomento con il percorso (`percorso`, `path`, `file`, `sorgente`, `url`, `uri`…); con il server
  della repo `ai-mcp-server`: `file_leggi`, `vedi_immagine`, `screenshot_pagina`, `leggi_pagina_web`,
  `file_elenca`, `file_cerca`. Contano anche i risultati con un'immagine di cui si conosce il percorso
  (il tool restituisce una sola immagine e il testo indica un solo percorso o URL d'immagine, es.
  `![...](url)` o un file `.png`, `.jpg`…: nel risultato compare `[immagine 1: percorso]`) e le risorse
  con un indirizzo.
- **Quando: solo durante la compattazione**, che rielabora comunque tutto il prompt. È il primo passo
  della compattazione: spesso basta a rientrare nella soglia senza riassunto, altrimenti il riassunto
  riceve i percorsi. Il punto fino a cui i file sono stati sostituiti viene salvato nel database e
  riapplicato uguale a ogni richiesta fino alla compattazione successiva: tra una compattazione e l'altra
  il prompt non cambia mai, così il motore d'inferenza (llama.cpp, strata...) riusa la cache invece di
  rielaborare i token già letti.
- **Cosa resta intero:** i risultati dell'ultimo giro (il modello non li ha ancora letti), gli errori, i
  risultati brevi (circa 300 token: di uno screenshot, per esempio, viene tolta solo l'immagine), le
  anteprime di una ricerca (più immagini senza percorso) e le immagini caricate dall'utente.
- **Database:** conserva sempre i contenuti originali, più il limite delle sostituzioni (riga `file_refs`).
- `FILE_KEEP_LAST=-1` disattiva la funzione.

Limiti:
- llama.cpp accetta solo testo, immagini e audio (wav e mp3). Degli altri file binari (PDF, archivi,
  documenti Office) e degli audio in altri formati il risultato riporta nome, tipo e dimensione.
- Con modelli che non accettano immagini o audio, llama.cpp rifiuterebbe la richiesta: imposta
  `TOOL_IMAGES=false` o `TOOL_AUDIO=false`. Nel risultato resta l'indicazione del contenuto non mostrato.

**Risultati più grandi del contesto.** Con `MAX_TOOL_RESULT_RATIO=auto` (default) il proxy calcola a
ogni giro lo spazio davvero libero e accorcia solo i risultati che non ci stanno, così non si arriva mai
all'errore di contesto superato di llama.cpp:

```
spazio per i risultati = n_ctx × COMPACT_THRESHOLD − spazio per la risposta − system prompt
                         − definizioni dei tool − riassunto massimo (COMPACT_SUMMARY_TOKENS)
                         − chiamata del tool − stima per immagini e audio (1024 token ciascuno)
```

- Lo spazio è diviso tra i risultati dello stesso giro: quelli piccoli restano interi, i grandi si
  dividono il resto.
- Un risultato accorciato mantiene inizio e fine, e al centro indica quanti caratteri mancano e perché.
- Al giro successivo la compattazione riassume i messaggi precedenti e tiene interi la chiamata e i
  suoi risultati: il prompt resta sotto la soglia di compattazione, con lo spazio per la risposta.
- I conteggi usano i token reali di llama.cpp (`/tokenize`). Per immagini e audio si usa una stima.
- Anche quando un risultato grande viene poi riassunto, il testo inviato al riassunto è misurato in
  token reali, perché JSON e codice hanno più token per carattere del testo normale.

Valori possibili: `auto`; `0` = nessun limite (un risultato più grande del contesto fa rispondere a
llama.cpp con un errore); un numero (es. `0.25`) = limite fisso, in frazione del contesto, per ogni risultato.

## Come funziona la compattazione

- `n_ctx` viene letto da llama.cpp (`GET /props`, fallback `GET /slots`) e aggiornato ogni
  `N_CTX_TTL` secondi: se cambi modello o contesto non serve riavviare il proxy.
- I token vengono contati con `/v1/chat/completions/input_tokens`; sulle versioni che non
  lo hanno si usa `/apply-template` + `/tokenize`, e in ultima istanza una stima.
- Primo passo, nei giri di tool precedenti all'ultimo (il modello non ha ancora letto i risultati
  dell'ultimo): i file aperti dai tool, tranne gli ultimi `FILE_KEEP_LAST`, diventano il loro percorso
  (vedi [Risultati dei tool](#risultati-dei-tool)) e gli altri risultati più grandi di
  `COMPACT_TOOL_RESULT_TOKENS` (default 1500 token: pagine web, navigazione, terminale...) vengono
  accorciati tenendo inizio e fine, con la nota «risultato accorciato durante la compattazione… se ti serve
  intero, ripeti la chiamata». Se basta a scendere sotto la soglia non serve nessun riassunto. Senza questo
  passo, nelle sessioni con risultati grandi la compattazione libera poco: i risultati recenti restano
  interi e da riassumere resta quasi nulla.
- Altrimenti i messaggi recenti restano intatti, quelli vecchi diventano un riassunto, messo in un
  messaggio subito dopo il system prompt. Il system prompt resta identico: le definizioni dei tool, che
  il template del modello mette subito dopo, restano nella cache del motore e non vengono rilette. Le
  conversazioni molto lunghe vengono riassunte a blocchi.
- **Traccia in chat.** Dopo una compattazione il motore d'inferenza rilegge il prompt dal riassunto in poi:
  con contesti grandi può richiedere decine di secondi.
  - **Riga di stato** sopra la risposta (Open WebUI), aggiornata mentre succede: «Compattazione della
    chat» (mentre il modello scrive il riassunto), «Caricamento della chat», poi «Caricamento della chat:
    22% (45s / 3m 25s)» (percentuale letta, tempo trascorso / tempo totale stimato, aggiornati ogni 2 secondi
    se la percentuale cambia), infine «Chat caricata». Il proxy la invia nel campo `event` dei chunk, che
    Open WebUI passa all'interfaccia; gli altri client lo ignorano. Solo con `LIVE_MARKDOWN=true`: senza, la
    chat resta testo semplice (es. da leggere a voce). Con `TOOLS_MARKDOWN=true` e `THINKING_MARKDOWN=true`, prima
    di ogni box e a fine risposta la barra viene chiusa e nascosta (ultimo aggiornamento con `hidden: true`); in
    caso di errore resta visibile. Se uno dei due è `false` la barra non sparisce mai: vedi
    [Barra degli aggiornamenti](#barra-degli-aggiornamenti). Se il prompt supera la soglia ma non c'è niente da riassumere
    (es. il peso è tutto nel messaggio in corso) la compattazione non parte e la riga non compare.
  - `TOOLS_MARKDOWN=true`: a caricamento finito (al primo token della risposta) **un solo box**
    «Compattazione della chat» con tutte le fasi: esito (token prima e dopo, messaggi riassunti, risultati
    alleggeriti) e caricamento (token letti e già in cache, tempo, token/s). Un box già scritto nel testo non
    si può aggiornare: per questo i dettagli arrivano alla fine e l'avanzamento sta nella riga di stato.
  - `TOOLS_MARKDOWN=false` con `TOOL_ANNOUNCEMENTS=true`: al posto del box le righe di testo «Compatto la
    chat...», «Ricarico la chat compattata...» e «Chat compattata caricata...». Con entrambe `false` al client
    non arriva niente.
  - Quando è il modello a chiamare il tool `compact_memory`, il box «Compattazione della chat» è quello del
    tool; a caricamento finito arriva il box «Caricamento della chat» con i dettagli del caricamento.
- **Riletture senza compattazione.** Il motore rilegge una parte lunga del prompt anche in altri casi: livello
  di ragionamento cambiato (con alcuni modelli, es. Qwen4 su strata, il livello è nella prima riga del
  prompt), cache del motore usata da un'altra chat, motore riavviato. Il proxy chiede sempre al motore
  l'avanzamento della lettura del prompt (`return_progress`, supportato da llama.cpp e strata) e, quando i
  token da leggere sono almeno `RELOAD_NOTICE_TOKENS` (default 10000), mostra nella riga di stato
  «Caricamento della chat», «Caricamento della chat: …%» e «Chat caricata» (con `LIVE_MARKDOWN=true`), più (con `TOOLS_MARKDOWN=true`)
  un solo box «Caricamento della chat» con i dettagli. La riga compare al primo dato di avanzamento, dopo il primo blocco letto.
  `RELOAD_NOTICE_TOKENS=0`: solo dopo una compattazione. I dati di avanzamento (`prompt_progress`) arrivano
  al client solo se li ha chiesti lui (es. interfaccia web di llama.cpp).
- **Quanto si riassume.** La parte recente che resta intatta deve stare in `COMPACT_TARGET` del contesto,
  tolti riserva per la risposta, riassunto, system prompt e definizioni dei tool. Nel conto entra anche il
  ragionamento dei messaggi: il proxy lo rimanda al motore e il template di molti modelli lo conserva (es.
  Qwen4), quindi occupa il prompt anche se non entra nei riassunti.
- Il prompt cambia solo durante la compattazione: tra una compattazione e l'altra ogni richiesta estende la
  precedente senza modificarla, e il motore d'inferenza rielabora solo i token nuovi.
- I ragionamenti non entrano nei riassunti: si riassumono solo il testo dei messaggi e le chiamate
  ai tool, e i blocchi di ragionamento rimandati dai client vengono tolti prima.
- Per le conversazioni nel database history il riassunto è salvato nel database. Per le richieste
  senza history i riassunti sono tenuti in cache (in memoria) per prefisso di conversazione: il client
  rimanda tutta la cronologia a ogni turno, ma il riassunto viene calcolato una volta sola.

### Motori d'inferenza diversi da llama.cpp (es. strata)

Il proxy funziona con qualunque motore che offra `/v1/chat/completions` in formato OpenAI, per esempio
[strata](https://github.com/niko1221/strata). Per misurare il contesto però usa endpoint propri di
llama.cpp (`/props`, `/slots`, `/v1/chat/completions/input_tokens`, `/apply-template`, `/tokenize`) che
altri motori possono non avere:

- **Contesto massimo:** se il motore non lo comunica, il proxy usa `DEFAULT_N_CTX` (default 8192) e lo
  segnala nel log all'avvio della prima richiesta. **Imposta `DEFAULT_N_CTX` al contesto con cui avvii il
  motore** (es. strata con `--context 64k`: `DEFAULT_N_CTX=65536`), altrimenti soglia di compattazione,
  spazio per i risultati dei tool e `context_status` sono calcolati su un contesto sbagliato.
- **Conteggio dei token:** senza endpoint di conteggio il proxy stima i token dalla lunghezza del testo e
  corregge la stima con i token reali che il motore riporta in ogni risposta (`usage.prompt_tokens`);
  nel log: «stima dei token corretta con i token reali del motore: fattore …».

## Cosa vede il client

Di default al client arriva solo il testo del modello, nel campo `content`: niente ragionamento, box o
aggiornamenti (es. una chat da leggere a voce). Il resto si attiva **singolarmente**, con variabili
indipendenti. I vecchi nomi `THINKING` e `CHAT_MARKDOWN` sono ignorati, con un avviso nel log: al loro posto
`THINKING_MARKDOWN` e `TOOLS_MARKDOWN` più `LIVE_MARKDOWN` (e `THINKING_LEVEL` al posto di `ENABLE_THINKING`).

| Variabile | Default | Con `true` |
|---|---|---|
| `THINKING_MARKDOWN` | `false` | il ragionamento del modello arriva al client nel campo standard `reasoning_content`. Con `false` il client non lo riceve, ma il modello ragiona comunque: per disattivare il ragionamento del modello c'è `THINKING_LEVEL` |
| `SPLIT_THINKING` | `false` | con `THINKING_MARKDOWN=true`, ogni ragionamento arriva come blocco `<think>...</think>` separato nel testo, nel punto in cui avviene (prima e dopo ogni tool), invece che in `reasoning_content` |
| `TOOLS_MARKDOWN` | `false` | dopo ogni tool il box `<details type="tool_calls">` con argomenti, risultato e immagini restituite: il markdown che sostituisce quello nativo di Open WebUI per le risposte dei tool. Anche i box di compattazione e caricamento della chat |
| `LIVE_MARKDOWN` | `false` | la barra degli aggiornamenti di Open WebUI sopra la risposta (evento `status`): compattazione, caricamento della chat con percentuale e tempi, avanzamento dei tool. Chiusa e nascosta prima di ogni box e a fine risposta, oppure sempre visibile se ragionamento o box non si vedono (vedi [Barra degli aggiornamenti](#barra-degli-aggiornamenti)) |
| `TOOL_ANNOUNCEMENTS` | `false` | prima di usare un tool una frase di inizio uso («Cerco tra i contatti...», vedi [Annunci dei tool](#annunci-dei-tool)), più gli avvisi del proxy («Compatto la chat...», «Ricarico la chat compattata...», «Chat compattata caricata...», «Ricarico la chat...», «Chat caricata...», ultimo giro senza tool) |
| `PROGRESS_PHRASES` | `false` | le [frasi di attesa](#frasi-di-attesa) durante ragionamenti e tool lunghi |

`<think>` e `<details …>` sono convenzioni di Open WebUI: gli altri client li mostrerebbero grezzi.
Lo standard OpenAI che segue llama.cpp non ha un campo per i risultati di tool eseguiti dal server:
senza `TOOLS_MARKDOWN` i client mostrano solo testo e ragionamento.

Con `THINKING_MARKDOWN=true`, `SPLIT_THINKING=true` e `TOOLS_MARKDOWN=true`, in Open WebUI una risposta con un tool appare come:
ragionamento → annuncio (se attivo) → box nativo del tool (argomenti in ingresso, risultato in uscita;
i tool falliti sono segnati come errore) → ragionamento → risposta. Il box compare quando il tool ha
finito.

Le immagini restituite da un tool (es. le anteprime di `cerca_immagini`, uno screenshot) compaiono
sotto il box, anche quando è chiuso, come quando Open WebUI esegue i tool da solo: il proxy le mette
nell'attributo `files` del box. Vengono mostrate all'utente anche con `TOOL_IMAGES=false`. Restano
salvate in base64 nella chat di Open WebUI, che quindi occupa più spazio; il proxy toglie i box dalla
cronologia rimandata dal client, quindi non pesano sul modello. Con `TOOLS_MARKDOWN=false` le immagini
dei tool arrivano solo al modello: per mostrarle all'utente il modello deve scrivere il loro markdown nella
risposta (`![descrizione](URL)`).

Con `SPLIT_THINKING=false` Open WebUI unisce tutti i ragionamenti in un solo blocco in cima alla
risposta, perché tratta così `reasoning_content` quando c'è già del testo (anche box e annunci sono testo).
Il blocco resta chiuso con la durata del primo ragionamento: il timer non riprende con quelli successivi.
Per un blocco con la sua durata per ogni ragionamento serve `SPLIT_THINKING=true`.

### Barra degli aggiornamenti

Con `LIVE_MARKDOWN=true` la barra sopra la risposta di Open WebUI mostra le fasi mentre succedono
(compattazione, caricamento della chat, avanzamento dei tool). Se ragionamento e box sono visibili
(`THINKING_MARKDOWN=true` e `TOOLS_MARKDOWN=true`) la barra viene nascosta prima di ogni box e a fine
risposta, perché le stesse informazioni sono già nella chat. Se uno dei due è `false` la barra resta come
traccia di quello che è successo (cliccandola Open WebUI mostra lo storico delle fasi):

- con `THINKING_MARKDOWN=false`, «Ragionamento...» quando il modello inizia a ragionare e «Ragionamento: 12s»
  quando ha finito, a ogni giro;
- con `TOOLS_MARKDOWN=false`, «Titolo del tool...» all'inizio di ogni tool e «Titolo del tool» alla fine,
  anche per i tool che non inviano avanzamento;
- l'ultimo aggiornamento è sempre chiuso, quindi a fine risposta la barra non resta animata.

Ragionamenti, box, annunci e frasi di attesa non tornano al modello nei turni successivi: se un
client li rimanda nella cronologia, il proxy li toglie.

## Annunci dei tool

Con `TOOL_ANNOUNCEMENTS=true` il proxy annuncia l'uso di un tool con frasi brevi e naturali,
adatte alle conversazioni vocali: per esempio «Cerco tra i contatti...» o «Verifico se conosco il
contatto...» al posto del nome del tool. Con `false` (default) le frasi non vengono nemmeno generate.

- **Generazione una volta sola.** Quando il proxy si collega al server MCP, chiede allo stesso modello
  (llama.cpp) 5 frasi per ogni tool, partendo da titolo e descrizione. La generazione avviene in
  background, **5 tool per richiesta** (il ragionamento si fa una volta per gruppo), e **solo per i tool
  che non hanno ancora frasi**: al riavvio, o quando il proxy si ricollega al server MCP, i tool già
  fatti non vengono rigenerati.
- **Come vengono generate.** Per ogni gruppo di 5 tool:
  1. **generazione**: il modello scrive 5 frasi per tool seguendo un prompt con regole precise (italiano
     corretto, verbo all'inizio alla prima persona come «Cerco» o «Controllo», da 2 a 6 parole, lo scopo
     dell'azione per l'utente e non i passaggi tecnici, solo azioni che il tool fa davvero, frasi valide per
     qualunque uso del tool, niente riempitivi né costruzioni pesanti), con esempi buoni e da evitare;
  2. **revisione**: un secondo prompt, con le stesse regole, chiede al modello di rileggere le frasi
     proposte e di correggere o sostituire quelle sbagliate;
  3. **validazione frase per frase**: un terzo prompt chiede al modello di controllare ogni singola frase
     (verbo al presente e non al passato o all'infinito, azione che il tool fa davvero, valida per ogni uso,
     naturale e chiara, senza riempitivi né costruzioni vietate) e di elencare solo quelle da correggere,
     con la correzione e un motivo breve. Corregge solo violazioni chiare delle regole, non preferenze di
     stile; le correzioni devono essere in italiano corretto e non identiche alle altre frasi del tool
     (frasi simili vanno bene). Nel log compare ogni correzione con il motivo;
  4. **controllo automatico** delle regole verificabili nel codice: la prima parola deve essere un verbo
     alla prima persona (finisce in «o»), niente «Vado a», «Sto per», «Procedo a/con», niente riempitivi
     finali («adesso», «subito»…), al massimo 7 parole. Le frasi scartate compaiono nel log con il motivo.

  Se la revisione non dà frasi valide si usano quelle generate; se la validazione non risponde per un
  tool si usano le frasi della revisione. Un tool con meno di 3 frasi valide viene
  rigenerato una volta alla fine; se ne restano meno di 2 usa le frasi generiche. Il modello lavora senza
  ragionamento, con i parametri di campionamento (temperatura, top_p…) impostati in `llama-server`; con
  `ANNOUNCEMENTS_THINKING=true` il ragionamento si attiva (a prescindere da `THINKING_LEVEL`): frasi un
  po' più curate, ma generazione molto più lenta, anche 15 minuti per gruppo, con llama.cpp occupato. I
  testi completi sono `GENERATION_PROMPT`, `REVIEW_PROMPT`, `VALIDATION_PROMPT` e `RULES` in
  `announcements.py`. Ogni gruppo di 5 tool richiede circa 2 minuti.
- **File degli annunci: `tool_announcements.json`**, nella stessa cartella del database history. Con il
  servizio systemd della repo è `/var/lib/llm-proxy/tool_announcements.json`; il percorso si cambia con
  `ANNOUNCEMENTS_FILE`. Le frasi sono raggruppate per **URL del server MCP**, così tool con lo stesso
  nome su server diversi non si sovrascrivono:

  ```json
  {
    "http://192.168.1.11:8000/mcp": {
      "rubrica_cerca": {
        "titolo": "Cerca contatti",
        "frasi": ["Cerco tra i contatti...", "Verifico se conosco il contatto...", "Recupero il contatto..."],
        "versione": 2,
        "generato": "2026-11-20 10:15:00"
      }
    }
  }
  ```

  Il file si può modificare a mano: le modifiche valgono dal riavvio successivo del proxy. Per
  rigenerare le frasi di un tool basta cancellarne la voce e riavviare.
- **Versione del prompt.** `versione` indica con quale versione del prompt sono state generate le frasi.
  Quando il prompt viene migliorato, le voci generate con la versione precedente vengono rigenerate
  automaticamente. Per conservare le frasi di un tool che hai corretto a mano, aggiungi
  `"manuale": true` alla sua voce: non verrà mai rigenerata.
- **Frasi generiche.** Finché le frasi di un tool non sono pronte, o se la generazione non riesce (si
  riprova alla connessione successiva), il proxy usa frasi generiche come «Un attimo...» o
  «Ci lavoro...».
- **Log.** Per ogni richiesta il log riporta durata, `finish_reason` e lunghezza di testo e ragionamento;
  per un tool senza frasi valide anche la parte finale del testo ricevuto. `finish_reason=length`
  significa che il ragionamento ha esaurito i token prima della risposta. Per seguire la generazione:
  `journalctl -u llm-proxy -f | grep annunci`.
- **Una volta per tool.** All'interno di una risposta l'annuncio compare solo quando cambia il tool:
  cinque download di fila producono un solo «Scarico i file...». La frase è scelta a caso tra quelle del
  tool, senza ripetere l'ultima usata.
- Gli annunci non tornano al modello: se un client li rimanda nella cronologia, il proxy li toglie.

Se llama.cpp ha un solo slot, ogni generazione sostituisce la conversazione che aveva in cache: il
messaggio successivo dell'utente viene rielaborato per intero. Succede solo la prima volta per ogni tool.

## Frasi di attesa

Quando ragionamenti lunghi e tool si susseguono, la chat può restare a lungo senza testo e sembrare
bloccata (con un assistente vocale: silenzio). Con `PROGRESS_PHRASES=true` il proxy scrive una
frase di attesa dopo
`PROGRESS_FIRST_SECONDS` secondi senza testo visibile (default 10), poi una ogni `PROGRESS_EVERY_SECONDS`
(default 20) finché il silenzio continua:

```
Sto ragionando...

Ancora qualche secondo...
```

- **Testo visibile:** il testo scritto dal modello, gli annunci dei tool, gli avvisi del proxy e i box
  dei tool. I ragionamenti non contano, perché non vengono letti ad alta voce. Ogni testo visibile fa
  ripartire il conteggio dai 10 secondi.
- **Frasi adatte alla fase**, scelte a caso senza ripetere l'ultima e preferendo quelle non ancora usate
  nella risposta; quando quelle della fase sono esaurite si usano le generiche:

  | Fase | Quando | Esempio |
  |---|---|---|
  | `attesa` | llama.cpp elabora la richiesta, prima del primo token | «Sto elaborando la richiesta...» |
  | `risultati` | dopo un tool, llama.cpp legge i risultati | «Sto leggendo i risultati...» |
  | `ragionamento` | il modello ragiona | «Sto ragionando...» |
  | `preparazione` | il modello scrive gli argomenti di una chiamata (es. un file lungo) | «Sto preparando l'operazione...» |
  | `strumento` | un tool è in esecuzione | «L'operazione richiede un po' di tempo...» |
  | `generiche` | in tutte le fasi, dopo quelle della fase | «Sto ancora elaborando...» |

- **Personalizzazione:** le frasi di default sono in `progress_phrases.example.json`. Per cambiarle:
  ```bash
  cp /opt/llm-proxy/progress_phrases.example.json /opt/llm-proxy/progress_phrases.json && nano /opt/llm-proxy/progress_phrases.json && systemctl restart llm-proxy
  ```
  `progress_phrases.json` è escluso da git, quindi gli aggiornamenti non lo toccano. Un altro percorso si
  indica con `PROGRESS_PHRASES_FILE`.
- Con `SPLIT_THINKING=true` la frase chiude il blocco `<think>` in corso, così resta visibile; il
  ragionamento riprende in un blocco nuovo sotto la frase.
- Le frasi non tornano al modello: non vengono salvate nella sua risposta e, se un client le rimanda
  nella cronologia, il proxy le toglie.
- Nei momenti senza frasi il proxy invia dei keepalive SSE invisibili (anche mentre llama.cpp elabora un
  prompt lungo), per evitare timeout del client o del reverse proxy: con l'intervallo chiesto dal client in
  `sse_ping_interval`, altrimenti ogni 15 secondi.
- `PROGRESS_PHRASES=false` (default) disattiva le frasi.

## Nome del modello

Di default i client vedono i nomi dei modelli del motore d'inferenza. `MODEL_NAME`, se impostata,
sostituisce il nome del **primo** modello (quello che il proxy usa): in `/v1/models` (e `/models`), nel
campo `model` delle risposte e nel nome mostrato dall'interfaccia web di llama.cpp (`/props`). Gli altri
modelli restano visibili con il loro nome. Quando un client chiede il nome scelto, il proxy lo traduce
nel nome del modello del motore. Vale con le funzioni del proxy attive: l'inoltro puro
(`ENABLE_PROXY_FEATURES=false`) non modifica nulla.

## Avanzamento dei tool

I tool del server MCP possono inviare aggiornamenti mentre lavorano, con le notifiche di avanzamento di
MCP (`notifications/progress`: lato server `await ctx.report_progress(progress, total, message)`). Il proxy
le chiede a ogni chiamata e le mostra nella **riga di stato** di Open WebUI sopra la risposta, aggiornata al
massimo una volta al secondo con l'ultimo dato:

```
Ricerca sul web: Scarico la pagina 3 di 10 · 3/10 (30%)
```

Titolo del tool, messaggio del tool e, se il tool indica il totale, avanzamento e percentuale. A tool finito
la barra viene chiusa (e nascosta, se ragionamento e box sono visibili), poi arriva il box (con `TOOLS_MARKDOWN=true`). Solo con `LIVE_MARKDOWN=true`. I tool che non inviano avanzamento
funzionano come prima. Lato server, con streamable HTTP le risposte devono essere in streaming (SSE): con
risposte JSON semplici le notifiche non arrivano.

## Stato del contesto (tool `context_status`)

Il proxy espone al modello il tool `context_status` («Stato del contesto»), accanto a
`compact_memory`. Il modello lo usa quando l'utente chiede quanta memoria resta, o prima di operazioni
che produrranno risultati grandi. Restituisce per esempio:

```
Contesto usato: 18450 token su 65536 (28%), liberi 47086 token.
Compattazione automatica oltre 80% (52428 token): mancano 33978 token.
Nessuna parte della conversazione è stata ancora riassunta.
Messaggi nel contesto: 24. File aperti dai tool ancora interi: 2 (restano interi gli ultimi 3, i precedenti diventano il loro percorso).
```

`ENABLE_CONTEXT_TOOL=0` lo toglie.

## Interfaccia web di llama.cpp

Il proxy inoltra a llama.cpp tutto ciò che non gestisce, compresa la sua interfaccia web: basta aprire
`http://IP-DEL-PROXY:8081/` (o l'indirizzo di nginx). Le chat fatte da lì passano dal proxy, quindi
hanno system prompt, tool MCP, history e compattazione, e il ragionamento è mostrato in modo nativo.

- Con `PROXY_API_KEYS` impostata la pagina si apre senza chiave (come fa llama.cpp con i suoi file
  statici); la chiave va inserita nelle impostazioni dell'interfaccia (API Key) e vale per le richieste.
- **Ripresa degli stream.** Se la connessione si interrompe (rete, telefono in standby, pagina
  ricaricata), l'interfaccia chiede di riprendere la risposta dal punto in cui era arrivata. Il proxy
  gestisce lo stesso protocollo di llama-server (`POST /v1/streams/lookup`, `GET /v1/stream`,
  `DELETE /v1/stream`): per le richieste con l'intestazione `X-Conversation-Id`, che l'interfaccia invia
  sempre, produce la risposta in background e ne conserva i byte (al massimo 4 MB, per 5 minuti dopo la
  fine). Se il client si disconnette la risposta continua fino alla fine e viene salvata nel database
  history; riaprendo la conversazione l'interfaccia la ritrova. Il tasto Stop (`DELETE /v1/stream`)
  interrompe davvero la risposta, giri di tool compresi, e salva la parte prodotta. Gli altri client
  (senza `X-Conversation-Id`) funzionano come prima.
- **Keepalive.** L'interfaccia considera interrotto uno stream da cui non arriva nulla per qualche
  secondo: il proxy invia i keepalive SSE con l'intervallo chiesto dal client in `sse_ping_interval`
  (l'interfaccia chiede 1 secondo; senza richiesta ogni 15 secondi), in tutte le attese: elaborazione
  del prompt, tool, compattazione, ragionamento non inviato al client.
- Funzioni dell'interfaccia che usano endpoint propri di llama.cpp (es. i tool integrati con
  `--tools`) vengono inoltrate così come sono; i tool inviati dall'interfaccia con le richieste di
  chat sono scartati, come per gli altri client: il modello usa i tool MCP del proxy.
- **Con nginx:** la configurazione della repo (`deploy/nginx-llm-proxy.conf`) pubblica solo `/v1/`, quindi
  da internet l'interfaccia non si apre. Per pubblicarla usa il blocco alternativo indicato nel file e in
  [docs/NGINX.md](docs/NGINX.md): il proxy chiede comunque la API key per tutto tranne le pagine
  dell'interfaccia.

## Tasto Stop

Open WebUI ferma una risposta chiudendo la connessione verso il proxy, mentre l'interfaccia web di
llama.cpp manda `DELETE /v1/stream`. In entrambi i casi il proxy ferma l'agente:

- **Nessun altro giro:** la generazione in corso su llama.cpp si interrompe e non partono altri tool.
- **Tool in esecuzione annullato:** il proxy annulla la chiamata e il server MCP riceve
  `notifications/cancelled` (con i server che lo gestiscono il tool si ferma). Nella cronologia la
  chiamata resta con il risultato «strumento interrotto dall'utente (tasto Stop)… l'operazione potrebbe
  essere stata eseguita in tutto o in parte»; i tool dello stesso giro già conclusi conservano il loro
  risultato.
- **Turno salvato sempre** nel database history: messaggio dell'utente, ragionamenti, chiamate e
  risultati dei tool, testo parziale e la nota «(Risposta interrotta dall'utente con il tasto Stop…)».
  Al turno successivo il modello sa cosa è già stato fatto e che è stato fermato, e non ripete per
  errore un'operazione già eseguita.
- **Compattazione:** se lo Stop arriva durante una compattazione, anche questa viene annullata.

Con l'interfaccia di llama.cpp una semplice disconnessione (rete, scheda sospesa) non è uno Stop: la
risposta continua per poter essere ripresa (vedi [Interfaccia web di llama.cpp](#interfaccia-web-di-llamacpp)).
Le richieste **non in streaming** usano lo stesso ciclo: se il client chiude la connessione si fermano
allo stesso modo.

## Timeout

- **Tool:** un tool MCP che resta senza segni di attività per `MCP_TOOL_TIMEOUT` secondi (default 600;
  0 = nessun limite) viene annullato e il modello riceve un errore che lo spiega. Il conteggio riparte a
  ogni aggiornamento di avanzamento inviato dal tool (vedi [Avanzamento dei tool](#avanzamento-dei-tool)):
  un tool lungo che si fa sentire non viene annullato.
- **Motore d'inferenza:** se il motore non invia nulla per `LLAMA_READ_TIMEOUT` secondi (default 900) la
  richiesta viene considerata bloccata e il client riceve un errore.
- **Connessione al server MCP persa durante un tool:** il proxy si riconnette. Ripete la chiamata solo
  per i tool in sola lettura (`readOnlyHint`); per gli altri (es. invio di un'email) avvisa il modello
  che l'operazione potrebbe essere stata eseguita o no, invece di rischiare di eseguirla due volte.

## Richieste di servizio di Open WebUI

Dopo ogni risposta Open WebUI chiede al modello titolo, tag e domande suggerite (e, se attivi,
query di ricerca, completamento automatico, emoji). Sono richieste con un prompt che inizia con
`### Task:` (o, per emoji e scelta dei tool, con le frasi fisse di Open WebUI): il proxy le riconosce e
le inoltra al motore **così come sono**, senza system prompt, tool, history e ragionamento. Senza questo
riconoscimento finivano nel database come conversazioni nuove, con i tool a disposizione e, con un motore
a uno slot, ogni richiesta toglieva dalla cache la conversazione vera, che al turno successivo andava
riletta da capo. Nel log: `richiesta di servizio del client ... inoltrata senza tool né history`.

Con un motore a uno slot anche le richieste di servizio occupano la cache: se non ti servono, si
disattivano nelle impostazioni di Open WebUI (Pannello di amministrazione → Impostazioni → Interfaccia:
generazione di titolo, tag e domande suggerite), oppure si affidano a un altro modello.

## Attivare o disattivare il ragionamento

`THINKING_LEVEL` decide se e quanto il modello ragiona (thinking) prima di rispondere:

| Valore | Effetto |
|---|---|
| `false` (default) | ragionamento disattivato in ogni richiesta: risposte più rapide e meno token |
| `true` | ragionamento attivato in ogni richiesta, con il livello deciso dal motore |
| `low`, `medium`, `high`, `xhigh`... | ragionamento attivato con quel livello di effort |
| `auto` | il proxy non interviene: decidono il motore (`--reasoning`), il template del modello o il client |

Tranne con `auto`, l'impostazione del proxy prevale su quella inviata dal client. Il proxy invia al motore
`chat_template_kwargs.enable_thinking` (letto dai template Qwen e simili) e `reasoning_effort`: `"none"` per
disattivare, che le versioni recenti di llama.cpp e strata applicano con qualunque template, oppure il
livello scelto. I livelli passano così come sono, perché ogni motore ha i suoi: strata li applica ai suoi
modelli (per alcuni `high` equivale a `xhigh`), llama.cpp li passa al template (es. gpt-oss con `low`,
`medium`, `high`); i modelli con solo acceso/spento, come Qwen3, li trattano come `true`. Le richieste di
servizio di Open WebUI e i riassunti della compattazione sono sempre senza ragionamento.
Su versioni meno recenti, con modelli che non usano `enable_thinking`, la disattivazione potrebbe non
avere effetto: in quel caso usa `--reasoning off` all'avvio di `llama-server`.

### Livello di ragionamento di una chat (tool `reasoning_effort`)

Il tool «Livello ragionamento» ha un parametro facoltativo, `effort`.

- **Senza `effort`** mostra il livello attivo e da dove viene (scelto per la chat, `THINKING_LEVEL` o
  deciso dal motore) e i livelli previsti dal **template del modello**, letto da `/props` (llama.cpp e
  strata): es. Qwen4 su strata `xhigh, high, low, off` (predefinito `high`). Il motore può accettare anche
  altri nomi per gli stessi livelli (strata su Qwen4 tratta `medium` come `high`); se il template non li
  elenca, il tool lo dice.
- **Con `effort`** cambia il livello per la **sola chat in corso**, al posto di `THINKING_LEVEL`. Il modello
  lo fa quando l'utente lo chiede («ragiona di più», «rispondi senza ragionare», «imposta l'effort a
  xhigh»). Il livello può essere:

- `spento` o `acceso` (livello deciso dal motore);
- un livello di effort qualsiasi (`low`, `high`, `xhigh`, `max`...): il proxy non lo confronta con un elenco,
  perché i motori non pubblicano i livelli accettati;
- `predefinito`, che torna a `THINKING_LEVEL`.

Il nuovo livello vale già dal passaggio successivo della stessa risposta e poi per tutta la chat. Viene
salvato nel database history con il turno in cui è cambiato, quindi segue rami e rigenerazioni:
rigenerando un messaggio precedente al cambio, quel ramo usa ancora il livello di prima.

**Livello non accettato.** Se il motore risponde con un errore a una richiesta con il livello della chat, il
proxy la ripete con il livello di prima (o con quello predefinito). Se così va a buon fine, il livello
viene annullato e il modello riceve dal tool l'errore del motore (es. `unknown reasoning effort`), così
lo riferisce all'utente; con `TOOL_ANNOUNCEMENTS` compare anche un avviso in chat. Se fallisce anche la
seconda richiesta, l'errore non dipendeva dal livello: resta il livello scelto e l'errore arriva al client
come sempre.

Il tool c'è solo con la history attiva (serve a ricordare il livello); `ENABLE_THINKING_TOOL=0` lo toglie.

## Statistiche (token e velocità)

Il proxy restituisce i campi `usage` e `timings` di llama.cpp. In streaming si trovano nell'ultimo chunk, insieme a
`finish_reason`, più il chunk standard con `choices: []` se il client chiede
`stream_options.include_usage`. Quando una risposta richiede più giri di tool:

- `completion_tokens`, `prompt_n`, `predicted_n` e i tempi sono la **somma** di tutti i giri;
  le velocità (`*_per_second`, `*_per_token_ms`) sono ricalcolate sui totali;
- `prompt_tokens` è il contesto dell'ultima richiesta a llama.cpp, e `cache_n` è calcolato in modo
  che `cache_n + prompt_n + predicted_n` resti il contesto reale occupato;
- il tempo di esecuzione dei tool MCP non è incluso.

## Tool call scritte come testo

A volte i modelli "thinking" scrivono la chiamata a un tool **dentro il ragionamento**
(o nel testo della risposta) invece di emetterla come tool call, ad esempio:

```
<tool_call> <function=terminale_esegui> <parameter=comando> ls -la </parameter> </function> </tool_call>
```

llama.cpp riconosce le tool call solo nella risposta, quindi le vede come semplice testo: il turno
finisce senza tool call e la risposta si interrompe. Quando un giro finisce senza tool call, il
proxy cerca queste chiamate nel ragionamento e nel testo (formato XML dei modelli Qwen e formato
JSON `<tool_call>{"name": ..., "arguments": ...}</tool_call>`) e le esegue come se fossero arrivate
correttamente. Vengono considerati solo i tool esistenti, e ogni recupero è segnalato nel log
come `WARNING`. Le chiamate scritte nel **ragionamento** vengono eseguite solo se il tool è in sola
lettura: lì il modello può anche solo valutare un'azione (es. un invio) senza volerla eseguire. Queste chiamate vengono anche tolte dalla cronologia, perché il modello non
le prenda a esempio.

Se nel log compaiono spesso, conviene aggiornare llama.cpp e verificare che `llama-server`
usi `--jinja` con il template corretto del modello.

## System prompt

Il modello riceve **solo** il system prompt del proxy (`system_prompt.txt`). Tutti i messaggi
`system` e `developer` inviati dal client vengono rimossi, in qualunque punto della conversazione.

Con Open WebUI questo significa che non arrivano al modello neanche il prompt impostato sul
modello in Open WebUI, le memorie dell'utente e il contesto RAG/Knowledge, se Open WebUI li
inserisce come messaggio di sistema. Le istruzioni vanno quindi messe in `system_prompt.txt`.

In coda al system prompt il proxy aggiunge la **data e l'ora di inizio della conversazione**, nel fuso
`TIMEZONE` (default `Europe/Rome`), con l'invito a usare lo strumento apposito per la data e l'ora
correnti. Restano le stesse per tutta la conversazione e nei suoi rami: così il system prompt non
cambia tra un messaggio e l'altro e llama.cpp riusa la parte di prompt già elaborata.

Subito dopo aggiunge l'**ID della conversazione** (l'UUID del database history), per i tool del server
MCP che lo richiedono. Anche questo resta lo stesso per tutta la conversazione; un ramo (rigenerazione o
modifica di un messaggio) è una nuova conversazione e ha un nuovo ID. Le richieste senza history (database
disattivato o non disponibile) non hanno un ID.

## Giri di tool e protezione dai loop

Di default (`MAX_TOOL_ROUNDS=0`) una risposta può usare **quanti giri di tool servono**. Il proxy
interrompe solo i **loop**: se il modello ripete `TOOL_REPEAT_LIMIT` volte di seguito (default 3) la
stessa chiamata, cioè stesso tool e stessi argomenti, ottenendo lo stesso risultato, il giro successivo
è senza tool. Il risultato conta: controllare più volte lo stato di un comando in background, con un
risultato che cambia, non è un loop.

Con `MAX_TOOL_ROUNDS` maggiore di 0 c'è anche un tetto ai giri, come rete di sicurezza contro un modello
che chiama tool sempre diversi senza fermarsi (es. `MAX_TOOL_ROUNDS=100`).

Nel giro senza tool il modello viene avvisato: invece di annunciare un'azione che non può eseguire
("Procedo con l'invio!"), spiega cosa ha fatto e cosa resta da fare e chiede come procedere.
Eventuali tool call in quel giro vengono ignorate. In chat compare
`Interrotta la ripetizione di "<tool>"` oppure `Limite di N giri di strumenti raggiunto`, e nel log un
`WARNING`. Per proseguire basta rispondere «continua».

## Inoltro puro e log degli scambi

Per capire se un comportamento del modello dipende dal proxy si possono confrontare due modalità:

- `ENABLE_PROXY_FEATURES=true` (default): tutte le funzioni del proxy;
- `ENABLE_PROXY_FEATURES=false`: **inoltro puro**. `/v1/chat/completions` arriva a llama.cpp esattamente
  come lo invia il client e la risposta torna al client così com'è, anche in streaming: niente system
  prompt, tool MCP, history, compattazione, annunci, protezione dai loop o recupero delle tool call. Il
  proxy non si collega al server MCP: i tool restano quelli del client (es. quelli configurati in
  Open WebUI), come se il client fosse collegato direttamente a llama.cpp.

Con `LOG_EXCHANGES=true` ogni scambio viene scritto in un file per modalità, nella cartella del database
history (con il servizio `/var/lib/llm-proxy/`): `exchanges-avanzata.jsonl` con le funzioni attive ed
`exchanges-inoltro.jsonl` con l'inoltro puro. Il percorso si può fissare con `EXCHANGE_LOG`. Una riga JSON
per evento:

| Evento | Contenuto |
|---|---|
| `client_request` | la richiesta come arriva dal client |
| `llama_request` | cosa viene inviato a llama.cpp, cioè cosa vede il modello (con le funzioni attive, una per ogni giro di tool) |
| `llama_response` | la risposta di llama.cpp, ricomposta anche in streaming: testo, ragionamento, tool call, `finish_reason` |
| `client_response` | cosa riceve il client (con le funzioni attive comprende annunci e box dei tool) |

Gli eventi della stessa richiesta hanno lo stesso `request_id`; immagini e audio in base64 sono abbreviati.
Il log contiene le conversazioni intere: attivalo solo quando serve e cancellalo dopo l'analisi.
Per seguire una richiesta:

```bash
grep '"request_id": "<id>"' /var/lib/llm-proxy/exchanges-avanzata.jsonl
```

## Diagnostica

Per ogni risposta il log riporta una riga `risposta conclusa` con giri, tool eseguiti,
`finish_reason` dell'ultimo giro e lunghezza del testo finale. Per capire perché un turno si è
chiuso (per esempio con un'azione annunciata ma non eseguita):

```bash
journalctl -u llm-proxy --since "10 min ago" | grep -E "risposta conclusa|WARNING"
```

| Nel log | Significato |
|---|---|
| `ultimo giro senza tool` | il modello ha ripetuto in loop la stessa chiamata, oppure ha usato tutti i `MAX_TOOL_ROUNDS` giri (il `WARNING` precedente dice quale) |
| `WARNING ... finish_reason=tool_calls ma senza tool call` | il modello ha provato a chiamare un tool, ma la chiamata era malformata o non riconosciuta da llama.cpp |
| `WARNING ... finish_reason=length` | risposta troncata dal limite di token |
| `finish_reason=stop` senza avvisi | il modello ha scelto di chiudere il turno |

## Test

I test automatici sono in `tests/`: avviano un finto motore d'inferenza (`tests/mock_llama.py`), un
server MCP di prova (`tests/mock_mcp.py`) e il proxy vero, e controllano le funzioni principali (tool,
history, rami, Stop, timeout, ripresa degli stream, richieste di servizio, compattazione,
configurazione). Su GitHub vengono eseguiti a ogni push (`.github/workflows/tests.yml`). In locale:

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt -r requirements-dev.txt && venv/bin/pytest -q
```

## Limiti

- Viene gestito solo `/v1/chat/completions`. Gli altri endpoint passano invariati, senza
  system prompt né tool.
- Senza id della chat, due conversazioni con gli stessi identici messaggi dell'utente non si
  distinguono: il proxy riprende la più recente. Con `X-OpenWebUI-Chat-Id` questo non succede.
- La cache in memoria dei riassunti, usata solo per le richieste senza history, si svuota al riavvio.
