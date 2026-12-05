.pragma library

// The bar icon's few words, built in for the 8 interface languages of Chords. The language is
// Chords' own setting (settings.json "language"), else the system's (LC_ALL, LC_MESSAGES, LANG).

var LANGUAGES = ["en", "de", "fr", "es", "it", "pt", "nl", "pl"]

function systemLanguage(lcAll, lcMessages, lang) {
  var values = [lcAll, lcMessages, lang]
  for (var i = 0; i < values.length; i++) {
    var code = String(values[i] || "").toLowerCase().split(/[_.@-]/)[0]
    if (code === "c" || code === "posix" || code === "") continue
    return LANGUAGES.indexOf(code) >= 0 ? code : "en"
  }
  return "en"
}

function resolve(setting, systemCode) {
  return setting && setting !== "auto" && LANGUAGES.indexOf(setting) >= 0 ? setting : systemCode
}

var STRINGS = {
  en: { tip: "Chords: open or close · right click: practise the last song · middle click: settings",
        playing: "Chords: playing {0}", listening: "Chords: listening to the desktop’s sound",
        busy: "Chords: finding the chords…", microphone: "Chords: the microphone is on" },
  de: { tip: "Chords: öffnen oder schließen · Rechtsklick: den letzten Song üben · Mittelklick: Einstellungen",
        playing: "Chords: spielt {0}", listening: "Chords: hört den Ton des Desktops",
        busy: "Chords: sucht die Akkorde…", microphone: "Chords: das Mikrofon ist an" },
  fr: { tip: "Chords : ouvrir ou fermer · clic droit : travailler le dernier morceau · clic du milieu : réglages",
        playing: "Chords : lecture de {0}", listening: "Chords : écoute le son du bureau",
        busy: "Chords : recherche des accords…", microphone: "Chords : le microphone est activé" },
  es: { tip: "Chords: abrir o cerrar · clic derecho: practicar la última canción · clic central: ajustes",
        playing: "Chords: reproduciendo {0}", listening: "Chords: escuchando el sonido del escritorio",
        busy: "Chords: buscando los acordes…", microphone: "Chords: el micrófono está activado" },
  it: { tip: "Chords: apri o chiudi · clic destro: esercitati sull’ultimo brano · clic centrale: impostazioni",
        playing: "Chords: in riproduzione {0}", listening: "Chords: ascolta l’audio del desktop",
        busy: "Chords: cerca gli accordi…", microphone: "Chords: il microfono è attivo" },
  pt: { tip: "Chords: abrir ou fechar · clique direito: praticar a última música · clique do meio: definições",
        playing: "Chords: a tocar {0}", listening: "Chords: a ouvir o som do ambiente de trabalho",
        busy: "Chords: a procurar os acordes…", microphone: "Chords: o microfone está ligado" },
  nl: { tip: "Chords: openen of sluiten · rechtsklik: het laatste nummer oefenen · middelklik: instellingen",
        playing: "Chords: speelt {0}", listening: "Chords: luistert naar het geluid van de desktop",
        busy: "Chords: zoekt de akkoorden…", microphone: "Chords: de microfoon staat aan" },
  pl: { tip: "Chords: otwórz lub zamknij · prawy klik: ćwicz ostatni utwór · środkowy klik: ustawienia",
        playing: "Chords: odtwarza {0}", listening: "Chords: słucha dźwięku pulpitu",
        busy: "Chords: szuka akordów…", microphone: "Chords: mikrofon jest włączony" }
}

function tr(lang, key, args) {
  var table = STRINGS[lang] || STRINGS.en
  var text = table[key] !== undefined ? table[key] : (STRINGS.en[key] !== undefined ? STRINGS.en[key] : key)
  return String(text).replace(/\{(\d+)\}/g, function(match, index) {
    var value = args && args[Number(index)]
    return value === undefined || value === null ? match : String(value)
  })
}
