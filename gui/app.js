"use strict";

function bootstrapToken() {
  const params = new URLSearchParams(location.search);
  const fromUrl = params.get("token") || "";
  if (fromUrl) {
    try { sessionStorage.setItem("guiToken", fromUrl); } catch (_e) { /* private mode */ }
    params.delete("token");
    const query = params.toString();
    history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
    return fromUrl;
  }
  try { return sessionStorage.getItem("guiToken") || ""; } catch (_e) { return ""; }
}
const token = bootstrapToken();
const $ = (id) => document.getElementById(id);
// Static DOM is cached once: language/theme/slider/poll paths must not
// rescan the document on every interaction or progress event.
const i18nTextNodes = [...document.querySelectorAll("[data-i18n]")];
const i18nHtmlNodes = [...document.querySelectorAll("[data-i18n-html]")];
const i18nAttrNodes = [...document.querySelectorAll("[data-i18n-attr]")];
const langRadios = [...document.querySelectorAll('input[name="langPref"]')];
const themeRadios = [...document.querySelectorAll('input[name="themePref"]')];
const metaThemeColor = document.querySelector('meta[name="theme-color"]');
const metaColorScheme = document.querySelector('meta[name="color-scheme"]');
const darkSchemeQuery = typeof window.matchMedia === "function"
  ? window.matchMedia("(prefers-color-scheme: dark)") : null;
function setText(element, text) {
  if (element && element.textContent !== text) element.textContent = text;
}

const I18N = {
  it: {
    brandSub: "studio locale · JPEG XL + AV1", brandAria: "Archivio, ottimizzatore locale",
    githubAria: "Apri il progetto su GitHub", activityAria: "Attività recente",
    settings: "Impostazioni", language: "Lingua", theme: "Tema",
    themeSystem: "Sistema", themeLight: "Chiaro", themeDark: "Scuro", languageSystem: "Sistema",
    settingsNote: "Le preferenze restano su questo computer. I messaggi tecnici dell’ottimizzatore restano in italiano.",
    noUpload: "Nessun upload", statusReady: "Pronto",
    kicker: "Ottimizzatore locale · verifica prima di tutto",
    titleHtml: "Riduci l’archivio.<br><em>Gli originali restano.</em>",
    lede: "Foto in JPEG XL, video in AV1, in una copia separata. Ogni file viene decodificato e controllato: se il risultato non è più piccolo o non è sicuro, resta l’originale.",
    guarantee1Html: "<strong>Originali intatti</strong>Origine in sola lettura, mai modificata.",
    guarantee2Html: "<strong>Verifica decodifica</strong>Pixel, metadati e tracce ricontrollati.",
    guarantee3Html: "<strong>Fallback copia</strong>Se non conviene, copia invariata.",
    step1Title: "Origine e destinazione",
    step1Text: "Due cartelle diverse. I conflitti non vengono sovrascritti senza l’opzione dedicata. I percorsi relativi sono risolti rispetto alla cartella da cui hai lanciato la GUI.",
    inputLabel: "Cartella o archivio ZIP di origine",
    inputHintHtml: "Cartella oppure file <code>.zip</code>. JSON e altri formati restano invariati.",
    outputLabel: "Cartella di destinazione",
    outputHint: "Qui nasce il mirror ottimizzato. L’origine non viene mai modificata.",
    step2Title: "Quanto comprimere",
    step2Text: "Scegli un preset, poi rifinisci foto e video. I valori sono misurati su archivi reali.",
    presetArchiveDesc: "Foto JPEG ricostruita identica; video CRF 20, non lossless. Metadati e GPS restano.",
    presetArchiveSize: "Risparmio minore · fedeltà totale foto",
    presetBalancedName: "Consigliato",
    presetBalancedDesc: "Resa quasi identica a occhio nudo. Metadati rimossi.",
    presetBalancedSize: "Equilibrato · scelta misurata",
    presetCompactName: "Compatto",
    presetCompactDesc: "Più spazio, qualità ancora alta per archivi personali.",
    presetCompactSize: "Massimo risparmio",
    customPreset: "● Personalizzato attivo: nessun preset selezionato, valgono i valori qui sotto.",
    photoLabel: "Foto · qualità JPEG XL", photoScaleMin: "60 · più spazio", photoScaleMax: "100 · lossless",
    videoLabel: "Video · CRF AV1", videoScaleMin: "18 · più fedele", videoScaleMax: "40 · più piccolo",
    keepMetadataTitle: "Conserva i metadati",
    keepMetadataDesc: "EXIF, GPS, date, fotocamera e tag personali. Profilo ICC e orientamento restano sempre, anche a metadati spenti.",
    step3Title: "Avanzate",
    step3Text: "Parallelismo, audio e modalità di esecuzione. I valori predefiniti vanno bene quasi sempre.",
    advancedShow: "Mostra impostazioni avanzate", presetLabel: "Preset SVT-AV1",
    preset0: "0 · massima qualità", preset6: "6 · consigliato", preset8: "8 · più veloce", preset12: "12 · massima velocità",
    jxlEffortLabel: "Sforzo JPEG XL", jobsLabel: "Lavori paralleli", videoJobsLabel: "Video simultanei",
    audioLabel: "Audio", audioCopy: "Copia invariata", audioOpus: "Converti in Opus", opusBitrateLabel: "Bitrate Opus",
    verifyLabel: "Verifica approfondita dei metadati e dei pixel",
    resumeLabel: "Riprendi un lavoro interrotto", dryRunLabel: "Solo analisi, senza convertire",
    overwriteLabel: "Sovrascrivi file già presenti in destinazione",
    overwriteHint: "All’avvio verrà chiesta una conferma esplicita con la destinazione.",
    start: "Avvia ottimizzazione", startDry: "Avvia analisi", startRunning: "Elaborazione in corso…",
    actionNote: "Può durare a lungo: puoi interrompere e riprendere dal database di stato. Report CSV a ogni esecuzione.",
    panelKicker: "Prova in corso", runTitle: "Avanzamento", runIdle: "Nessuna elaborazione attiva",
    stop: "Interrompi", stopForce: "Forza interruzione", stopping: "Interruzione…", stoppingForce: "Interruzione forzata…",
    doneTitle: "Elaborazione completata", doneText: "Tutti i file sono stati elaborati.",
    statConverted: "Convertiti", statCopied: "Copiati", statSkipped: "Già fatti", statFailed: "Falliti",
    speedLabel: "Velocità", etaLabel: "Rimanente",
    summaryTitle: "Risultato", sumSourceLabel: "Origine elaborata", sumDestLabel: "Risultato", sumSavedLabel: "Risparmio",
    activityTitle: "Attività", logEmpty: "Qui compaiono i file elaborati e gli eventuali errori.",
    panelFoot: "Report CSV e stato di ripresa restano su questo computer.",
    colophon: "Colophon", infoTitle: "Informazioni",
    infoText: "Il progetto, le tecnologie usate e come vengono trattati i dati.",
    infoProjectTitle: "Progetto",
    infoProjectText: "Archivio è software libero GPL-3.0. Codice sorgente, segnalazioni e aggiornamenti su GitHub.",
    infoOssTitle: "Software open source", infoPrivacyTitle: "Dati e privacy",
    infoPrivacyHtml: "Nessun file lascia il computer. L'interfaccia ascolta solo su <code>127.0.0.1</code>; report e database restano in locale.",
    photoLossless: "Ricostruzione JPEG byte-identica: i metadati restano per forza.",
    photoHigh: "Molto conservativo: il risparmio è più contenuto, la resa è quasi indistinguibile.",
    photoMid: "A occhio nudo la differenza è minima; lo spazio risparmiato è netto.",
    photoLow: "Più aggressivo: utile per archivi personali, controlla qualche foto prima di cancellare l’originale.",
    audioOpusNote: "L’audio viene convertito in Opus.", audioCopyNote: "L’audio viene copiato senza ricodifica.",
    videoLow: "Molto conservativo: file più grandi, dettaglio massimo. {audio}",
    videoMid: "{audio} CRF più alto = file più piccolo.",
    videoHigh: "Più aggressivo: buono per video lunghi, meno indicato per clip con molto dettaglio. {audio}",
    files: "file", ofFiles: "{done} di {total} file, {pct}%",
    statusRunning: "In corso", statusDone: "Completato", statusError: "Errore",
    statusInterrupted: "Interrotto", statusWarn: "Con avvisi", statusReconnect: "Riconnessione…",
    statusNoToken: "Token mancante",
    runConverting: "Conversione in corso", runStarting: "Avvio dell’elaborazione",
    runInterrupted: "Elaborazione interrotta: puoi riprenderla.",
    runInterruptedInfo: "Elaborazione interrotta. Spunta «Riprendi un lavoro interrotto» per continuare.",
    runDryDone: "Analisi completata", runDone: "Elaborazione completata", runOptDone: "Ottimizzazione completata",
    runDryText: "{count} file analizzati{bytes} · nessun file scritto",
    runDoneCounts: "{converted} convertiti · {copied} copiati · nessun errore",
    runStartFailed: "Avvio non riuscito",
    runStartFailedError: "L’ottimizzatore non è partito (codice 2 senza elaborazione): controlla i parametri e riprova.",
    runWarnSubtitle: "Completato: alcuni file non sono stati elaborati.",
    runWarnTitle: "Elaborazione completata con avvisi",
    runWarnText: "Alcuni file non sono stati elaborati: gli originali sono stati conservati.",
    runNotDone: "Elaborazione non completata", runExitCode: "L’ottimizzatore è terminato con codice {code}.",
    planDone: "Analisi completata: {count} file da elaborare",
    photoUnavailable: "Conversione foto non disponibile: le foto vengono copiate invariate.",
    videoUnavailable: "Conversione video non disponibile: i video vengono copiati invariati.",
    omitted: "{count} eventi precedenti omessi per limite di memoria.",
    internalError: "Errore interno dell’ottimizzatore: dettagli nel terminale della GUI.",
    noSaving: "Nessun risparmio",
    sumConverted: "{count} convertiti", sumCopied: "{count} copiati", sumFailed: "{count} falliti",
    unknownError: "Errore sconosciuto",
    pollFailed: "Impossibile leggere lo stato dopo vari tentativi: {error}. L’elaborazione potrebbe continuare: ricarica la pagina per riprovare.",
    reconnectIn: "Connessione alla GUI persa: nuovo tentativo tra {seconds}s.",
    needPaths: "Indica la cartella di origine e quella di destinazione.",
    samePaths: "Origine e destinazione devono essere cartelle diverse.",
    overwriteConfirm: "Sovrascrivere i file già presenti in destinazione?\n\nOrigine: {input}\nDestinazione: {output}\n\nI file in conflitto nella destinazione verranno sostituiti.",
    stopHint: "Interruzione in corso: se non si ferma, premi «Forza interruzione».",
    openFromTerminal: "Apri l’interfaccia dal link stampato nel terminale.",
    configUnavailable: "Configurazione non disponibile: {error}",
    jobsHint: "Consigliato: {jobs} su {cores} core",
    logConverted: "Convertito", logCopied: "Copiato", logJsonCopied: "JSON copiato",
    logSkipped: "Già completato", logFailed: "Fallito",
    errorHttp: "Errore {status}",
  },
  en: {
    brandSub: "local studio · JPEG XL + AV1", brandAria: "Archivio, local optimizer",
    githubAria: "Open the project on GitHub", activityAria: "Recent activity",
    settings: "Settings", language: "Language", theme: "Theme",
    themeSystem: "System", themeLight: "Light", themeDark: "Dark", languageSystem: "System",
    settingsNote: "Preferences stay on this computer. The optimizer's technical messages remain in Italian.",
    noUpload: "No uploads", statusReady: "Ready",
    kicker: "Local optimizer · verification first",
    titleHtml: "Shrink the archive.<br><em>Originals stay untouched.</em>",
    lede: "Photos to JPEG XL, videos to AV1, in a separate copy. Every file is decoded and checked: if the result is not smaller or not safe, the original is kept.",
    guarantee1Html: "<strong>Originals intact</strong>Source is read-only, never modified.",
    guarantee2Html: "<strong>Decode verification</strong>Pixels, metadata and tracks re-checked.",
    guarantee3Html: "<strong>Copy fallback</strong>If it does not pay off, an unchanged copy.",
    step1Title: "Source and destination",
    step1Text: "Two different folders. Conflicts are not overwritten without the dedicated option. Relative paths are resolved from the folder you launched the GUI in.",
    inputLabel: "Source folder or ZIP archive",
    inputHintHtml: "A folder or a <code>.zip</code> file. JSON and other formats stay unchanged.",
    outputLabel: "Destination folder",
    outputHint: "The optimized mirror is created here. The source is never modified.",
    step2Title: "How much to compress",
    step2Text: "Pick a preset, then fine-tune photos and video. Values are measured on real archives.",
    presetArchiveDesc: "JPEG photo rebuilt identically; video CRF 20, not lossless. Metadata and GPS are kept.",
    presetArchiveSize: "Least saving · full photo fidelity",
    presetBalancedName: "Recommended",
    presetBalancedDesc: "Nearly identical to the naked eye. Metadata removed.",
    presetBalancedSize: "Balanced · measured choice",
    presetCompactName: "Compact",
    presetCompactDesc: "More space, still high quality for personal archives.",
    presetCompactSize: "Maximum saving",
    customPreset: "● Custom active: no preset selected, the values below apply.",
    photoLabel: "Photos · JPEG XL quality", photoScaleMin: "60 · more space", photoScaleMax: "100 · lossless",
    videoLabel: "Video · AV1 CRF", videoScaleMin: "18 · more faithful", videoScaleMax: "40 · smaller",
    keepMetadataTitle: "Keep metadata",
    keepMetadataDesc: "EXIF, GPS, dates, camera and personal tags. ICC profile and orientation always stay, even with metadata off.",
    step3Title: "Advanced",
    step3Text: "Parallelism, audio and run modes. The defaults are fine almost always.",
    advancedShow: "Show advanced settings", presetLabel: "SVT-AV1 preset",
    preset0: "0 · maximum quality", preset6: "6 · recommended", preset8: "8 · faster", preset12: "12 · maximum speed",
    jxlEffortLabel: "JPEG XL effort", jobsLabel: "Parallel jobs", videoJobsLabel: "Simultaneous videos",
    audioLabel: "Audio", audioCopy: "Copy unchanged", audioOpus: "Convert to Opus", opusBitrateLabel: "Opus bitrate",
    verifyLabel: "Deep verification of metadata and pixels",
    resumeLabel: "Resume an interrupted job", dryRunLabel: "Analysis only, no conversion",
    overwriteLabel: "Overwrite files already in the destination",
    overwriteHint: "An explicit confirmation with the destination will be asked at start.",
    start: "Start optimization", startDry: "Start analysis", startRunning: "Processing…",
    actionNote: "It can take a long time: you can interrupt and resume from the state database. A CSV report is written every run.",
    panelKicker: "Proof in progress", runTitle: "Progress", runIdle: "No active processing",
    stop: "Stop", stopForce: "Force stop", stopping: "Stopping…", stoppingForce: "Force stopping…",
    doneTitle: "Processing complete", doneText: "All files were processed.",
    statConverted: "Converted", statCopied: "Copied", statSkipped: "Already done", statFailed: "Failed",
    speedLabel: "Speed", etaLabel: "Remaining",
    summaryTitle: "Result", sumSourceLabel: "Source processed", sumDestLabel: "Result", sumSavedLabel: "Saved",
    activityTitle: "Activity", logEmpty: "Processed files and any errors appear here.",
    panelFoot: "CSV report and resume state stay on this computer.",
    colophon: "Colophon", infoTitle: "Information",
    infoText: "The project, the technologies used and how data is handled.",
    infoProjectTitle: "Project",
    infoProjectText: "Archivio is free software under GPL-3.0. Source code, issues and updates on GitHub.",
    infoOssTitle: "Open source software", infoPrivacyTitle: "Data and privacy",
    infoPrivacyHtml: "No file leaves the computer. The interface listens only on <code>127.0.0.1</code>; report and database stay local.",
    photoLossless: "Byte-identical JPEG reconstruction: metadata necessarily stays.",
    photoHigh: "Very conservative: less saving, rendering almost indistinguishable.",
    photoMid: "The difference is minimal to the naked eye; the saving is substantial.",
    photoLow: "More aggressive: fine for personal archives, check a few photos before deleting the original.",
    audioOpusNote: "Audio is converted to Opus.", audioCopyNote: "Audio is copied without re-encoding.",
    videoLow: "Very conservative: larger files, maximum detail. {audio}",
    videoMid: "{audio} Higher CRF = smaller file.",
    videoHigh: "More aggressive: good for long videos, less suited to detailed clips. {audio}",
    files: "files", ofFiles: "{done} of {total} files, {pct}%",
    statusRunning: "Running", statusDone: "Complete", statusError: "Error",
    statusInterrupted: "Interrupted", statusWarn: "With warnings", statusReconnect: "Reconnecting…",
    statusNoToken: "Missing token",
    runConverting: "Conversion in progress", runStarting: "Starting processing",
    runInterrupted: "Processing interrupted: you can resume it.",
    runInterruptedInfo: "Processing interrupted. Tick “Resume an interrupted job” to continue.",
    runDryDone: "Analysis complete", runDone: "Processing complete", runOptDone: "Optimization complete",
    runDryText: "{count} files analysed{bytes} · no file written",
    runDoneCounts: "{converted} converted · {copied} copied · no errors",
    runStartFailed: "Start failed",
    runStartFailedError: "The optimizer did not start (code 2 without processing): check the parameters and retry.",
    runWarnSubtitle: "Complete: some files were not processed.",
    runWarnTitle: "Processing complete with warnings",
    runWarnText: "Some files were not processed: the originals were kept.",
    runNotDone: "Processing not complete", runExitCode: "The optimizer exited with code {code}.",
    planDone: "Analysis complete: {count} files to process",
    photoUnavailable: "Photo conversion unavailable: photos are copied unchanged.",
    videoUnavailable: "Video conversion unavailable: videos are copied unchanged.",
    omitted: "{count} earlier events omitted due to memory limit.",
    internalError: "Internal optimizer error: details in the GUI terminal.",
    noSaving: "No saving",
    sumConverted: "{count} converted", sumCopied: "{count} copied", sumFailed: "{count} failed",
    unknownError: "Unknown error",
    pollFailed: "Could not read status after several attempts: {error}. Processing may continue: reload the page to retry.",
    reconnectIn: "Connection to the GUI lost: retrying in {seconds}s.",
    needPaths: "Enter the source and destination folders.",
    samePaths: "Source and destination must be different folders.",
    overwriteConfirm: "Overwrite files already in the destination?\n\nSource: {input}\nDestination: {output}\n\nConflicting files in the destination will be replaced.",
    stopHint: "Stopping: if it does not stop, press “Force stop”.",
    openFromTerminal: "Open the interface from the link printed in the terminal.",
    configUnavailable: "Configuration unavailable: {error}",
    jobsHint: "Recommended: {jobs} on {cores} cores",
    logConverted: "Converted", logCopied: "Copied", logJsonCopied: "JSON copied",
    logSkipped: "Already complete", logFailed: "Failed",
    errorHttp: "Error {status}",
  },
  fr: {
    brandSub: "studio local · JPEG XL + AV1", brandAria: "Archivio, optimiseur local",
    githubAria: "Ouvrir le projet sur GitHub", activityAria: "Activité récente",
    settings: "Paramètres", language: "Langue", theme: "Thème",
    themeSystem: "Système", themeLight: "Clair", themeDark: "Sombre", languageSystem: "Système",
    settingsNote: "Les préférences restent sur cet ordinateur. Les messages techniques de l’optimiseur restent en italien.",
    noUpload: "Aucun envoi", statusReady: "Prêt",
    kicker: "Optimiseur local · vérification d’abord",
    titleHtml: "Réduisez l’archive.<br><em>Les originaux restent intacts.</em>",
    lede: "Photos en JPEG XL, vidéos en AV1, dans une copie séparée. Chaque fichier est décodé et contrôlé : si le résultat n’est pas plus petit ou pas sûr, l’original est conservé.",
    guarantee1Html: "<strong>Originaux intacts</strong>Source en lecture seule, jamais modifiée.",
    guarantee2Html: "<strong>Vérification du décodage</strong>Pixels, métadonnées et pistes revérifiés.",
    guarantee3Html: "<strong>Copie de secours</strong>Si ce n’est pas rentable, copie inchangée.",
    step1Title: "Source et destination",
    step1Text: "Deux dossiers différents. Les conflits ne sont pas écrasés sans l’option dédiée. Les chemins relatifs sont résolus depuis le dossier de lancement de l’interface.",
    inputLabel: "Dossier source ou archive ZIP",
    inputHintHtml: "Un dossier ou un fichier <code>.zip</code>. JSON et autres formats restent inchangés.",
    outputLabel: "Dossier de destination",
    outputHint: "Le miroir optimisé est créé ici. La source n’est jamais modifiée.",
    step2Title: "Niveau de compression",
    step2Text: "Choisissez un préréglage, puis ajustez photos et vidéo. Valeurs mesurées sur des archives réelles.",
    presetArchiveDesc: "Photo JPEG reconstruite à l’identique ; vidéo CRF 20, pas sans perte. Métadonnées et GPS conservés.",
    presetArchiveSize: "Gain minimal · fidélité photo totale",
    presetBalancedName: "Recommandé",
    presetBalancedDesc: "Rendu presque identique à l’œil nu. Métadonnées supprimées.",
    presetBalancedSize: "Équilibré · choix mesuré",
    presetCompactName: "Compact",
    presetCompactDesc: "Plus d’espace, qualité encore élevée pour les archives personnelles.",
    presetCompactSize: "Gain maximal",
    customPreset: "● Personnalisé actif : aucun préréglage sélectionné, les valeurs ci-dessous s’appliquent.",
    photoLabel: "Photos · qualité JPEG XL", photoScaleMin: "60 · plus d’espace", photoScaleMax: "100 · sans perte",
    videoLabel: "Vidéo · CRF AV1", videoScaleMin: "18 · plus fidèle", videoScaleMax: "40 · plus petit",
    keepMetadataTitle: "Conserver les métadonnées",
    keepMetadataDesc: "EXIF, GPS, dates, appareil et étiquettes personnelles. Profil ICC et orientation restent toujours, même métadonnées désactivées.",
    step3Title: "Avancé",
    step3Text: "Parallélisme, audio et modes d’exécution. Les valeurs par défaut conviennent presque toujours.",
    advancedShow: "Afficher les paramètres avancés", presetLabel: "Préréglage SVT-AV1",
    preset0: "0 · qualité maximale", preset6: "6 · recommandé", preset8: "8 · plus rapide", preset12: "12 · vitesse maximale",
    jxlEffortLabel: "Effort JPEG XL", jobsLabel: "Tâches parallèles", videoJobsLabel: "Vidéos simultanées",
    audioLabel: "Audio", audioCopy: "Copie inchangée", audioOpus: "Convertir en Opus", opusBitrateLabel: "Débit Opus",
    verifyLabel: "Vérification approfondie des métadonnées et des pixels",
    resumeLabel: "Reprendre un travail interrompu", dryRunLabel: "Analyse seulement, sans convertir",
    overwriteLabel: "Écraser les fichiers déjà dans la destination",
    overwriteHint: "Une confirmation explicite avec la destination sera demandée au démarrage.",
    start: "Lancer l’optimisation", startDry: "Lancer l’analyse", startRunning: "Traitement en cours…",
    actionNote: "Cela peut durer longtemps : vous pouvez interrompre et reprendre depuis la base d’état. Rapport CSV à chaque exécution.",
    panelKicker: "Preuve en cours", runTitle: "Avancement", runIdle: "Aucun traitement actif",
    stop: "Arrêter", stopForce: "Forcer l’arrêt", stopping: "Arrêt…", stoppingForce: "Arrêt forcé…",
    doneTitle: "Traitement terminé", doneText: "Tous les fichiers ont été traités.",
    statConverted: "Convertis", statCopied: "Copiés", statSkipped: "Déjà faits", statFailed: "Échoués",
    speedLabel: "Vitesse", etaLabel: "Restant",
    summaryTitle: "Résultat", sumSourceLabel: "Source traitée", sumDestLabel: "Résultat", sumSavedLabel: "Gain",
    activityTitle: "Activité", logEmpty: "Les fichiers traités et les erreurs apparaissent ici.",
    panelFoot: "Rapport CSV et état de reprise restent sur cet ordinateur.",
    colophon: "Colophon", infoTitle: "Informations",
    infoText: "Le projet, les technologies utilisées et le traitement des données.",
    infoProjectTitle: "Projet",
    infoProjectText: "Archivio est un logiciel libre GPL-3.0. Code source, signalements et mises à jour sur GitHub.",
    infoOssTitle: "Logiciels open source", infoPrivacyTitle: "Données et confidentialité",
    infoPrivacyHtml: "Aucun fichier ne quitte l’ordinateur. L’interface écoute seulement sur <code>127.0.0.1</code> ; rapport et base restent en local.",
    photoLossless: "Reconstruction JPEG identique à l’octet : les métadonnées restent forcément.",
    photoHigh: "Très conservateur : gain moindre, rendu presque indiscernable.",
    photoMid: "Différence minimale à l’œil nu ; gain d’espace net.",
    photoLow: "Plus agressif : adapté aux archives personnelles, vérifiez quelques photos avant de supprimer l’original.",
    audioOpusNote: "L’audio est converti en Opus.", audioCopyNote: "L’audio est copié sans réencodage.",
    videoLow: "Très conservateur : fichiers plus grands, détail maximal. {audio}",
    videoMid: "{audio} CRF plus élevé = fichier plus petit.",
    videoHigh: "Plus agressif : bien pour les longues vidéos, moins pour les clips détaillés. {audio}",
    files: "fichiers", ofFiles: "{done} sur {total} fichiers, {pct}%",
    statusRunning: "En cours", statusDone: "Terminé", statusError: "Erreur",
    statusInterrupted: "Interrompu", statusWarn: "Avec avertissements", statusReconnect: "Reconnexion…",
    statusNoToken: "Jeton manquant",
    runConverting: "Conversion en cours", runStarting: "Démarrage du traitement",
    runInterrupted: "Traitement interrompu : vous pouvez le reprendre.",
    runInterruptedInfo: "Traitement interrompu. Cochez « Reprendre un travail interrompu » pour continuer.",
    runDryDone: "Analyse terminée", runDone: "Traitement terminé", runOptDone: "Optimisation terminée",
    runDryText: "{count} fichiers analysés{bytes} · aucun fichier écrit",
    runDoneCounts: "{converted} convertis · {copied} copiés · aucune erreur",
    runStartFailed: "Échec du démarrage",
    runStartFailedError: "L’optimiseur n’a pas démarré (code 2 sans traitement) : vérifiez les paramètres et réessayez.",
    runWarnSubtitle: "Terminé : certains fichiers n’ont pas été traités.",
    runWarnTitle: "Traitement terminé avec avertissements",
    runWarnText: "Certains fichiers n’ont pas été traités : les originaux ont été conservés.",
    runNotDone: "Traitement non terminé", runExitCode: "L’optimiseur s’est terminé avec le code {code}.",
    planDone: "Analyse terminée : {count} fichiers à traiter",
    photoUnavailable: "Conversion photo indisponible : les photos sont copiées inchangées.",
    videoUnavailable: "Conversion vidéo indisponible : les vidéos sont copiées inchangées.",
    omitted: "{count} événements précédents omis pour limite de mémoire.",
    internalError: "Erreur interne de l’optimiseur : détails dans le terminal de l’interface.",
    noSaving: "Aucun gain",
    sumConverted: "{count} convertis", sumCopied: "{count} copiés", sumFailed: "{count} échoués",
    unknownError: "Erreur inconnue",
    pollFailed: "Impossible de lire l’état après plusieurs tentatives : {error}. Le traitement peut continuer : rechargez la page pour réessayer.",
    reconnectIn: "Connexion à l’interface perdue : nouvel essai dans {seconds}s.",
    needPaths: "Indiquez le dossier source et celui de destination.",
    samePaths: "Source et destination doivent être des dossiers différents.",
    overwriteConfirm: "Écraser les fichiers déjà dans la destination ?\n\nSource : {input}\nDestination : {output}\n\nLes fichiers en conflit dans la destination seront remplacés.",
    stopHint: "Arrêt en cours : s’il ne s’arrête pas, appuyez sur « Forcer l’arrêt ».",
    openFromTerminal: "Ouvrez l’interface depuis le lien imprimé dans le terminal.",
    configUnavailable: "Configuration indisponible : {error}",
    jobsHint: "Recommandé : {jobs} sur {cores} cœurs",
    logConverted: "Converti", logCopied: "Copié", logJsonCopied: "JSON copié",
    logSkipped: "Déjà terminé", logFailed: "Échoué",
    errorHttp: "Erreur {status}",
  },
};

let currentLangPref = "system";
let currentLang = "en";
let currentTheme = "system";
try {
  const savedLang = localStorage.getItem("archivio-lang");
  if (["system", "it", "en", "fr"].includes(savedLang)) currentLangPref = savedLang;
  const savedTheme = localStorage.getItem("archivio-theme");
  if (["light", "dark", "system"].includes(savedTheme)) currentTheme = savedTheme;
} catch (_e) { /* private mode: defaults apply */ }

function resolveLanguage(pref) {
  if (I18N[pref]) return pref;
  // System: first preferred language we support wins, else English.
  const nav = typeof navigator === "undefined" ? {} : navigator;
  const candidates = Array.isArray(nav.languages) && nav.languages.length
    ? nav.languages : [nav.language || ""];
  for (const candidate of candidates) {
    const primary = String(candidate).toLowerCase().split("-")[0];
    if (I18N[primary]) return primary;
  }
  return "en";
}

function t(key, params = {}) {
  let text = (I18N[currentLang] && I18N[currentLang][key]) || I18N.en[key] || key;
  for (const [name, value] of Object.entries(params)) {
    text = text.split(`{${name}}`).join(String(value));
  }
  return text;
}

function applyTheme(theme) {
  currentTheme = ["light", "dark", "system"].includes(theme) ? theme : "system";
  document.documentElement.dataset.theme = currentTheme;
  const dark = currentTheme === "dark" ||
    (currentTheme === "system" && Boolean(darkSchemeQuery && darkSchemeQuery.matches));
  if (metaThemeColor) metaThemeColor.content = dark ? "#181b1f" : "#eef1f2";
  if (metaColorScheme) {
    metaColorScheme.content = currentTheme === "system" ? "light dark" : currentTheme;
  }
  document.documentElement.dataset.resolvedTheme = dark ? "dark" : "light";
  themeRadios.forEach((radio) => {
    radio.checked = radio.value === currentTheme;
  });
  try { localStorage.setItem("archivio-theme", currentTheme); } catch (_e) { /* ignore */ }
}

function applyLanguage(pref) {
  currentLangPref = ["system", "it", "en", "fr"].includes(pref) ? pref : "system";
  currentLang = resolveLanguage(currentLangPref);
  document.documentElement.lang = currentLang;
  for (const element of i18nTextNodes) setText(element, t(element.dataset.i18n));
  for (const element of i18nHtmlNodes) element.innerHTML = t(element.dataset.i18nHtml);
  for (const element of i18nAttrNodes) {
    for (const pair of element.dataset.i18nAttr.split(";")) {
      const [attr, key] = pair.split(":");
      if (attr && key) element.setAttribute(attr, t(key));
    }
  }
  langRadios.forEach((radio) => {
    radio.checked = radio.value === currentLangPref;
  });
  try { localStorage.setItem("archivio-lang", currentLangPref); } catch (_e) { /* ignore */ }
  // Refresh dynamic labels that are not data-i18n driven.
  if (typeof syncPhoto === "function") syncPhoto();
  if (typeof syncVideo === "function") syncVideo();
  if (typeof setStartLabel === "function") setStartLabel();
  if (!running && !exited) {
    status("idle", t("statusReady"));
    const subtitle = document.getElementById("runSubtitle");
    if (subtitle && !sawSummary) subtitle.textContent = t("runIdle");
  }
}

const form = $("form");
const input = $("input");
const output = $("output");
const photoQuality = $("photoQuality");
const videoCrf = $("videoCrf");
const keepMetadata = $("keepMetadata");
const audioMode = $("audioMode");
const opusBitrate = $("opusBitrate");
const dryRun = $("dryRun");
const startBtn = $("startBtn");
const stopBtn = $("stopBtn");
const progressBar = $("progressBar");
const barFill = $("barFill");
const log = $("log");
const errorBox = $("errorBox");
const photoValue = $("photoValue");
const photoNote = $("photoNote");
const videoValue = $("videoValue");
const videoNote = $("videoNote");
const profileRadios = form ? [...form.querySelectorAll('input[name="profile"]')] : [];
const presetsGroup = form ? form.querySelector(".presets") : null;
const customPresetEl = $("customPreset");
const formControls = form ? [...form.querySelectorAll("input, select")] : [];
const startLabel = startBtn ? startBtn.querySelector("span") : null;
const percentEl = $("percent");
const fractionEl = $("fraction");
const runSubtitleEl = $("runSubtitle");
const statEls = {
  converted: $("statConverted"), copied: $("statCopied"),
  skipped: $("statSkipped"), failed: $("statFailed"),
};
const speedEl = $("speed");
const etaEl = $("eta");
const presetInput = $("preset");
const jxlEffortInput = $("jxlEffort");
const jobsInput = $("jobs");
const videoJobsInput = $("videoJobs");
const verifyInput = $("verify");
const overwriteInput = $("overwrite");
const resumeInput = $("resume");

const FALLBACK_PROFILES = {
  archive: { crf: 20, photo_quality: 100, keep_metadata: true },
  balanced: { crf: 28, photo_quality: 88, keep_metadata: false },
  compact: { crf: 32, photo_quality: 82, keep_metadata: false },
};

let profiles = FALLBACK_PROFILES;
let running = false;
let since = 0;
let pollTimer = null;
let lastCode = null;
let exited = false;
let interrupted = false;
let reportPath = "";
let formLocked = false;
let submitting = false;
let selectedProfile = "balanced";
let lastMatchedPreset = undefined;
let planInfo = null;
let sawStart = false;
let sawSummary = false;
let dryRunRun = false;
let stopRequested = false;
let pollFailures = 0;
let tracebackShown = false;

function status(state, text) {
  $("runStatus").dataset.state = state;
  $("statusText").textContent = text;
}

function api(path, options = {}) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 10000);
  return fetch(path, {
    ...options,
    signal: controller.signal,
    headers: {
      "Content-Type": "application/json",
      "X-GUI-Token": token,
      ...(options.headers || {}),
    },
  }).then(async (response) => {
    let body = {};
    try { body = await response.json(); } catch (_error) { /* empty body */ }
    if (!response.ok) {
      throw new Error(body.error || t("errorHttp", { status: response.status }));
    }
    return body;
  }).finally(() => window.clearTimeout(timer));
}

function humanBytes(value) {
  const n = Number(value) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let size = n / 1024;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  const digits = size >= 100 ? 0 : size >= 10 ? 1 : 2;
  return `${size.toFixed(digits).replace(".", ",")} ${units[index]}`;
}

function humanDuration(value) {
  const seconds = Math.max(0, Math.round(Number(value) || 0));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function setRangeFill(element) {
  const min = Number(element.min);
  const max = Number(element.max);
  const pct = ((Number(element.value) - min) / (max - min)) * 100;
  element.style.setProperty("--fill", `${pct}%`);
}

function syncPhoto() {
  const quality = Number(photoQuality.value);
  setText(photoValue, `q${quality}`);
  const lossless = quality === 100;
  keepMetadata.disabled = lossless;
  if (lossless) keepMetadata.checked = true;
  setText(photoNote, lossless
    ? t("photoLossless")
    : quality >= 90 ? t("photoHigh") : quality >= 80 ? t("photoMid") : t("photoLow"));
  setRangeFill(photoQuality);
}

function syncVideo() {
  const crf = Number(videoCrf.value);
  setText(videoValue, String(crf));
  const audioNote = audioMode.value === "opus" ? t("audioOpusNote") : t("audioCopyNote");
  setText(videoNote, crf <= 24
    ? t("videoLow", { audio: audioNote })
    : crf <= 30 ? t("videoMid", { audio: audioNote }) : t("videoHigh", { audio: audioNote }));
  setRangeFill(videoCrf);
}

function syncAudio() {
  opusBitrate.disabled = audioMode.value !== "opus";
}

function syncPresetState() {
  const quality = Number(photoQuality.value);
  const crf = Number(videoCrf.value);
  let matched = null;
  for (const [name, profile] of Object.entries(profiles)) {
    if (quality === profile.photo_quality && crf === profile.crf &&
        keepMetadata.checked === profile.keep_metadata) {
      matched = name;
      break;
    }
  }
  if (matched) selectedProfile = matched;
  if (matched === lastMatchedPreset) return;
  lastMatchedPreset = matched;
  // Custom means NO preset card is selected, visually or for assistive
  // tech: uncheck every radio and mark the group as custom so the cards
  // dim and the custom pill is the active selection.
  for (const radio of profileRadios) {
    radio.checked = radio.value === matched;
    if (!matched) radio.removeAttribute("checked");
  }
  if (presetsGroup) presetsGroup.dataset.state = matched ? "preset" : "custom";
  if (customPresetEl) customPresetEl.hidden = Boolean(matched);
}

function applyProfile(name) {
  const profile = profiles[name];
  if (!profile) return;
  selectedProfile = name;
  photoQuality.value = profile.photo_quality;
  videoCrf.value = profile.crf;
  keepMetadata.checked = profile.keep_metadata;
  syncPhoto();
  syncVideo();
  syncPresetState();
}

function presetTags() {
  for (const [name, profile] of Object.entries(profiles)) {
    const tag = document.querySelector(`[data-preset-tag="${name}"]`);
    if (tag) tag.textContent = `q${profile.photo_quality} · CRF ${profile.crf}`;
  }
}

function setFormLocked(locked) {
  formLocked = locked;
  for (const element of formControls) element.disabled = locked;
  startBtn.disabled = locked;
  if (!locked) {
    syncPhoto();
    syncAudio();
  }
}

function setStartLabel() {
  setText(startLabel, running
    ? t("startRunning")
    : dryRun.checked ? t("startDry") : t("start"));
}

function resetRunView() {
  exited = false;
  $("percent").textContent = "0%";
  $("fraction").textContent = `0 / 0 ${t("files")}`;
  barFill.style.transform = "scaleX(0)";
  progressBar.setAttribute("aria-valuenow", "0");
  for (const [id, value] of [["statConverted", "0"], ["statCopied", "0"], ["statSkipped", "0"], ["statFailed", "0"]]) {
    $(id).textContent = value;
  }
  $("speed").textContent = "—";
  $("eta").textContent = "—";
  $("currentFile").hidden = true;
  $("currentFile").textContent = "";
  $("summary").hidden = true;
  $("runDone").hidden = true;
  $("errorBox").hidden = true;
  $("toolsWarning").hidden = true;
  $("toolsWarning").textContent = "";
  planInfo = null;
  sawStart = false;
  sawSummary = false;
  tracebackShown = false;
  log.replaceChildren();
  const empty = document.createElement("li");
  empty.className = "log-empty";
  empty.textContent = t("logEmpty");
  log.append(empty);
  $("activityCount").textContent = "";
  reportPath = "";
}

function showError(message) {
  errorBox.classList.remove("info");
  errorBox.textContent = message;
  errorBox.hidden = false;
}

function showInfo(message) {
  errorBox.classList.add("info");
  errorBox.textContent = message;
  errorBox.hidden = false;
}

let logScrollQueued = false;
function addLog(item) {
  const empty = log.querySelector(".log-empty");
  if (empty) empty.remove();
  log.append(item);
  while (log.children.length > 60) log.firstElementChild.remove();
  // One scroll per frame even when a poll batch adds many rows: reading
  // scrollHeight per row forces repeated layout.
  if (!logScrollQueued) {
    logScrollQueued = true;
    const scroll = () => { logScrollQueued = false; log.scrollTop = log.scrollHeight; };
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(scroll);
    } else {
      scroll();
    }
  }
}

function fileLog(event) {
  const row = document.createElement("li");
  row.dataset.kind = event.status || "unknown";
  const body = document.createElement("div");
  const path = document.createElement("div");
  path.className = "log-path";
  path.textContent = event.source || event.destination || "file";
  body.append(path);

  const labels = {
    converted: t("logConverted"),
    copied: event.operation === "copy_json" ? t("logJsonCopied") : t("logCopied"),
    skipped: t("logSkipped"),
    failed: t("logFailed"),
  };
  const meta = document.createElement("div");
  meta.className = "log-meta";
  meta.textContent = labels[event.status] || event.operation || event.status || "";
  body.append(meta);

  if (event.error) {
    const error = document.createElement("div");
    error.className = "log-error";
    error.textContent = event.error;
    body.append(error);
  } else if (event.reason && event.status !== "converted") {
    const reason = document.createElement("div");
    reason.className = "log-meta";
    reason.textContent = event.reason;
    body.append(reason);
  }
  row.append(body);
  addLog(row);
}

function lineLog(message, isError = false) {
  const row = document.createElement("li");
  row.className = `log-line${isError ? " error" : ""}`;
  row.textContent = message;
  addLog(row);
}

function updateProgress(event) {
  const total = Number(event.total) || 0;
  const done = Number(event.done) || 0;
  const pct = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
  setText(percentEl, `${Math.round(pct)}%`);
  setText(fractionEl, `${done} / ${total} ${t("files")}`);
  barFill.style.transform = `scaleX(${pct / 100})`;
  progressBar.setAttribute("aria-valuenow", String(Math.round(pct)));
  progressBar.setAttribute("aria-valuetext", t("ofFiles", { done, total, pct: Math.round(pct) }));
  setText(statEls.converted, String(event.converted ?? 0));
  setText(statEls.copied, String(event.copied ?? 0));
  setText(statEls.skipped, String(event.skipped ?? 0));
  setText(statEls.failed, String(event.failed ?? 0));
  setText(speedEl, event.speed ? `${humanBytes(event.speed)}/s` : "—");
  setText(etaEl, event.eta ? humanDuration(event.eta) : "—");
  setText(runSubtitleEl, t("runConverting"));
  status("running", t("statusRunning"));
}

function finishRun(code) {
  running = false;
  submitting = false;
  stopRequested = false;
  pollFailures = 0;
  window.clearTimeout(pollTimer);
  setFormLocked(false);
  stopBtn.hidden = true;
  stopBtn.disabled = false;
  stopBtn.textContent = t("stop");
  setStartLabel();
  if (interrupted) {
    status("idle", t("statusInterrupted"));
    $("runSubtitle").textContent = t("runInterrupted");
    showInfo(t("runInterruptedInfo"));
    errorBox.focus();
    return;
  }
  if (code === 0) {
    const isDryRun = dryRunRun || (planInfo && !sawStart);
    status("done", t("statusDone"));
    $("runSubtitle").textContent = isDryRun ? t("runDryDone") : t("runDone");
    $("runDone").hidden = false;
    $("runDone").dataset.state = "ok";
    $("runDoneTitle").textContent = isDryRun ? t("runDryDone") : t("runOptDone");
    $("runDoneText").textContent = isDryRun
      ? t("runDryText", { count: planInfo ? planInfo.selected : 0, bytes: planInfo && planInfo.bytes ? ` · ${humanBytes(planInfo.bytes)}` : "" })
      : t("runDoneCounts", { converted: $("statConverted").textContent, copied: $("statCopied").textContent });
    $("runDone").focus();
    return;
  }
  if (code === 2 && !sawStart && !sawSummary && !planInfo) {
    status("error", t("statusError"));
    $("runSubtitle").textContent = t("runStartFailed");
    $("runDone").hidden = true;
    if (errorBox.hidden) {
      showError(t("runStartFailedError"));
    }
    errorBox.focus();
    return;
  }
  if (code === 2) {
    status("done", t("statusWarn"));
    $("runSubtitle").textContent = t("runWarnSubtitle");
    $("runDone").hidden = false;
    $("runDone").dataset.state = "warn";
    $("runDoneTitle").textContent = t("runWarnTitle");
    $("runDoneText").textContent = t("runWarnText");
    $("runDone").focus();
    return;
  }
  status("error", t("statusError"));
  $("runDone").hidden = true;
  $("runSubtitle").textContent = t("runNotDone");
  if (errorBox.hidden) showError(t("runExitCode", { code }));
  errorBox.focus();
}
function handleEvent(event) {
  switch (event.event) {
    case "plan": {
      const selected = Number(event.selected) || 0;
      planInfo = { selected, total: Number(event.total) || 0, bytes: Number(event.bytes_total) || 0 };
      $("runSubtitle").textContent = t("planDone", { count: selected });
      if (!running) $("fraction").textContent = `0 / ${selected} ${t("files")}`;
      break;
    }
    case "start": {
      sawStart = true;
      const total = Number(event.total) || 0;
      $("fraction").textContent = `0 / ${total} ${t("files")}`;
      $("runSubtitle").textContent = t("runStarting");
      break;
    }
    case "progress":
      updateProgress(event);
      break;
    case "file":
      if (event.source) {
        $("currentFile").hidden = false;
        $("currentFile").textContent = event.source;
        $("currentFile").title = event.source;
      }
      fileLog(event);
      break;
    case "tools": {
      const warnings = [];
      if (event.photo_ready === false) {
        warnings.push(t("photoUnavailable"));
      }
      if (event.video_ready === false) {
        warnings.push(t("videoUnavailable"));
      }
      if (Array.isArray(event.warnings)) {
        for (const warning of event.warnings) warnings.push(String(warning));
      }
      if (warnings.length) {
        const box = $("toolsWarning");
        box.textContent = warnings.join(" · ");
        box.hidden = false;
      }
      break;
    }
    case "omitted": {
      const count = Number(event.count) || 0;
      if (count > 0) lineLog(t("omitted", { count }));
      break;
    }
    case "reset":
      resetRunView();
      break;
    case "log": {
      const message = String(event.message || "").trim();
      if (!message) break;
      if (message.startsWith("Report CSV:")) reportPath = message.replace("Report CSV:", "").trim();
      if (/^Traceback/.test(message) || message.startsWith("File ")) {
        if (!tracebackShown) {
          tracebackShown = true;
          lineLog(t("internalError"), true);
        }
        break;
      }
      if (/^(ATTENZIONE|ERRORE|Report CSV|Interrotto)/.test(message)) {
        lineLog(message, /^ERRORE/.test(message));
      }
      break;
    }
    case "summary": {
      sawSummary = true;
      if (event.dry_run) {
        dryRunRun = true;
        planInfo = {
          selected: Number(event.selected ?? event.total) || 0,
          total: Number(event.total) || 0,
          bytes: Number(event.bytes_total) || 0,
        };
      }
      $("summary").hidden = false;
      $("sumSource").textContent = humanBytes(event.src_done);
      $("sumDest").textContent = humanBytes(event.dst_done);
      const saved = Number(event.saved) || 0;
      const percent = Number(event.percent) || 0;
      $("sumSaved").textContent = saved > 0
        ? `${humanBytes(saved)} (${percent.toFixed(1).replace(".", ",")}%)`
        : t("noSaving");
      const parts = [
        t("sumConverted", { count: event.converted }),
        t("sumCopied", { count: event.copied }),
        t("sumFailed", { count: event.failed }),
        humanDuration(event.elapsed),
      ];
      $("sumFoot").textContent = `${parts.join(" · ")}${reportPath ? ` · report: ${reportPath}` : ""}`;
      break;
    }
    case "error": {
      if (event.interrupted) {
        interrupted = true;
        break;
      }
      status("error", t("statusError"));
      $("runSubtitle").textContent = t("runNotDone");
      showError(String(event.message || t("unknownError")));
      break;
    }
    case "finished":
      lastCode = Number(event.code);
      break;
    case "exit":
      exited = true;
      lastCode = Number.isFinite(lastCode) ? lastCode : Number(event.code) || 0;
      break;
    default:
      break;
  }
}

async function poll() {
  if (!running) return;
  try {
    const data = await api(`/api/status?since=${since}`);
    pollFailures = 0;
    since = data.next;
    for (const event of data.events) handleEvent(event);
    running = Boolean(data.running);
    if (running) {
      pollTimer = window.setTimeout(poll, 420);
    } else {
      finishRun(lastCode ?? 0);
    }
  } catch (error) {
    pollFailures += 1;
    if (pollFailures >= 20) {
      running = false;
      submitting = false;
      setFormLocked(false);
      stopBtn.hidden = true;
      status("error", t("statusError"));
      showError(t("pollFailed", { error: error.message }));
      errorBox.focus();
      return;
    }
    const delay = Math.min(8000, 500 * 2 ** Math.min(pollFailures - 1, 4));
    status("running", t("statusReconnect"));
    $("runSubtitle").textContent = t("reconnectIn", { seconds: Math.round(delay / 1000) });
    pollTimer = window.setTimeout(poll, delay);
  }
}
function payload() {
  return {
    input: input.value,
    output: output.value,
    profile: profileRadios.find((radio) => radio.checked)?.value || selectedProfile,
    photo_quality: Number(photoQuality.value),
    crf: Number(videoCrf.value),
    keep_metadata: keepMetadata.checked,
    preset: Number(presetInput.value),
    jxl_effort: Number(jxlEffortInput.value),
    jobs: Number(jobsInput.value),
    video_jobs: Number(videoJobsInput.value),
    audio_mode: audioMode.value,
    opus_bitrate: opusBitrate.value,
    verify: verifyInput.checked,
    overwrite: overwriteInput.checked,
    resume: resumeInput.checked,
    dry_run: dryRun.checked,
  };
}

async function startRun(event) {
  event.preventDefault();
  if (running || formLocked || submitting) return;
  if (!input.value.trim() || !output.value.trim()) {
    showError(t("needPaths"));
    input.focus();
    return;
  }
  if (input.value === output.value) {
    showError(t("samePaths"));
    output.focus();
    return;
  }
  if (overwriteInput.checked && !dryRun.checked) {
    const confirmed = window.confirm(t("overwriteConfirm", { input: input.value, output: output.value }));
    if (!confirmed) return;
  }
  // Synchronous lock: a second submit cannot slip in during the await.
  submitting = true;
  startBtn.disabled = true;
  resetRunView();
  interrupted = false;
  lastCode = null;
  dryRunRun = dryRun.checked;
  stopRequested = false;
  pollFailures = 0;
  try {
    await api("/api/start", { method: "POST", body: JSON.stringify(payload()) });
    running = true;
    submitting = false;
    since = 0;
    setFormLocked(true);
    stopBtn.hidden = false;
    stopBtn.disabled = false;
    stopBtn.textContent = t("stop");
    setStartLabel();
    status("running", t("statusRunning"));
    $("runSubtitle").textContent = t("runStarting");
    stopBtn.focus();
    pollTimer = window.setTimeout(poll, 300);
  } catch (error) {
    submitting = false;
    setFormLocked(false);
    status("error", t("statusError"));
    showError(error.message);
    errorBox.focus();
  }
}
async function stopRun() {
  const force = stopRequested;
  stopBtn.disabled = true;
  stopBtn.textContent = force ? t("stoppingForce") : t("stopping");
  try {
    await api("/api/stop", { method: "POST", body: JSON.stringify({ force }) });
    if (!force) {
      stopRequested = true;
      stopBtn.disabled = false;
      stopBtn.textContent = t("stopForce");
      $("runSubtitle").textContent = t("stopHint");
    }
  } catch (error) {
    showError(error.message);
    stopBtn.disabled = false;
    stopBtn.textContent = force ? t("stopForce") : t("stop");
  }
}
async function init() {
  if (!token) {
    status("error", t("statusNoToken"));
    showError(t("openFromTerminal"));
    startBtn.disabled = true;
    return;
  }
  try {
    const config = await api("/api/config");
    profiles = config.profiles || FALLBACK_PROFILES;
    presetTags();
    if (config.defaults) {
      presetInput.value = String(config.defaults.preset ?? 6);
      jxlEffortInput.value = String(config.defaults.jxl_effort ?? 7);
      jobsInput.value = String(config.defaults.jobs ?? 4);
      if (config.recommended) {
        $("jobsHint").textContent = t("jobsHint", { jobs: config.recommended.jobs, cores: config.cpu_count });
      }
      videoJobsInput.value = String(config.defaults.video_jobs ?? 1);
      audioMode.value = config.defaults.audio_mode || "copy";
      opusBitrate.value = config.defaults.opus_bitrate || "160k";
    }
  } catch (error) {
    showError(t("configUnavailable", { error: error.message }));
  }
  applyProfile("balanced");
  syncVideo();
  syncAudio();
  setStartLabel();
  const brand = document.querySelector(".brand");
  if (brand) brand.href = "/";

  try {
    const data = await api("/api/status?since=0");
    since = data.next;
    for (const event of data.events) handleEvent(event);
    running = Boolean(data.running);
    if (exited && !running) {
      finishRun(lastCode ?? 0);
    } else if (running) {
      setFormLocked(true);
      stopBtn.hidden = false;
      status("running", t("statusRunning"));
      $("runSubtitle").textContent = t("runConverting");
      pollTimer = window.setTimeout(poll, 420);
    }
  } catch (_error) {
    // A fresh server has no run yet; this is not a user-facing failure.
  }
}

langRadios.forEach((radio) => {
  radio.addEventListener("change", () => applyLanguage(radio.value));
});
themeRadios.forEach((radio) => {
  radio.addEventListener("change", () => applyTheme(radio.value));
});
window.addEventListener?.("languagechange", () => {
  if (currentLangPref === "system") applyLanguage("system");
});
const settingsBox = $("settingsBox");
if (settingsBox) {
  document.addEventListener("click", (event) => {
    if (settingsBox.open && !settingsBox.contains(event.target)) {
      settingsBox.open = false;
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && settingsBox.open) {
      settingsBox.open = false;
      settingsBox.querySelector("summary")?.focus();
    }
  });
}
if (darkSchemeQuery) {
  const onSchemeChange = () => {
    if (currentTheme === "system") applyTheme("system");
  };
  if (typeof darkSchemeQuery.addEventListener === "function") {
    darkSchemeQuery.addEventListener("change", onSchemeChange);
  } else if (typeof darkSchemeQuery.addListener === "function") {
    darkSchemeQuery.addListener(onSchemeChange);
  }
}
// Settings are cosmetic: a failure here must never block the form below.
try { applyTheme(currentTheme); } catch (_e) { /* keep CSS default */ }
try { applyLanguage(currentLangPref); } catch (_e) { /* keep static text */ }

form.addEventListener("submit", startRun);
stopBtn.addEventListener("click", stopRun);
photoQuality.addEventListener("input", () => { syncPhoto(); syncPresetState(); });
videoCrf.addEventListener("input", () => { syncVideo(); syncPresetState(); });
keepMetadata.addEventListener("change", syncPresetState);
audioMode.addEventListener("change", () => { syncAudio(); syncVideo(); });
dryRun.addEventListener("change", setStartLabel);
profileRadios.forEach((radio) => {
  radio.addEventListener("change", () => applyProfile(radio.value));
});

init();
