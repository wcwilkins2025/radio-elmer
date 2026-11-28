/* Radio Elmer: Learn radio. The course, the services compared, the path chooser and the paths.
   Plain data so the desktop app and the website can both show it. No AI is needed for any of it.
   Facts checked 2026-11-28 against the FCC rules: FRS power 47 CFR 95.567; GMRS power 95.1767,
   family use 95.1705, identification 95.1751; amateur identification 97.119, exams 97.503.
   Fees: GMRS licence $35 for 10 years; amateur licence $35 FCC fee plus the exam team's fee (often $0-15).
   Text conventions: paragraphs are plain strings; *word* is shown bold. */
(function (root) {
  "use strict";

  const PICS = {
    // simplex vs repeater
    repeater: `<svg viewBox="0 0 520 190" role="img" aria-label="Simplex: two radios talk directly. Repeater: both talk through a tower on a hill.">
      <g font-size="13" fill="currentColor"><text x="10" y="18" font-weight="700">Simplex: radio to radio</text>
      <text x="275" y="18" font-weight="700">Through a repeater</text></g>
      <g stroke="currentColor" stroke-width="2" fill="none">
        <rect x="30" y="120" width="16" height="34" rx="3"/><rect x="200" y="120" width="16" height="34" rx="3"/>
        <path d="M50 130 Q123 95 196 130" stroke-dasharray="5 4"/>
        <path d="M260 170 L390 70 L500 170"/><path d="M390 70 v-28"/><circle cx="390" cy="38" r="5"/>
        <rect x="285" y="125" width="14" height="30" rx="3"/><rect x="470" y="125" width="14" height="30" rx="3"/>
        <path d="M303 125 Q340 70 384 44" stroke-dasharray="5 4"/><path d="M396 44 Q440 70 468 125" stroke-dasharray="5 4"/>
      </g>
      <g font-size="12" fill="currentColor"><text x="10" y="180">A mile or two, if nothing is in the way</text>
      <text x="280" y="186">Listens on one frequency, repeats on another</text></g></svg>`,
    // line of sight
    sight: `<svg viewBox="0 0 520 170" role="img" aria-label="A radio on a hill sees much further than one in a valley.">
      <g stroke="currentColor" stroke-width="2" fill="none">
        <path d="M0 150 Q130 60 230 150 Q330 150 520 150"/>
        <rect x="120" y="72" width="12" height="24" rx="2"/><rect x="300" y="128" width="12" height="22" rx="2"/>
        <path d="M134 80 L470 140" stroke-dasharray="5 4"/><path d="M312 130 L360 118" stroke-dasharray="5 4"/>
      </g><g font-size="12" fill="currentColor"><text x="60" y="60">On the hill: sees for miles</text><text x="280" y="115">In the valley: blocked</text></g></svg>`,
    // the frequency ruler
    bands: `<svg viewBox="0 0 520 120" role="img" aria-label="Where the services sit, from 27 MHz to 470 MHz.">
      <g stroke="currentColor" stroke-width="2"><path d="M10 60 H510"/></g>
      <g font-size="12" fill="currentColor" text-anchor="middle">
        <rect x="20" y="40" width="40" height="20" fill="#b9874a"/><text x="40" y="85">CB 27</text>
        <rect x="150" y="40" width="36" height="20" fill="#5f8a5a"/><text x="168" y="85">2 m ham</text><text x="168" y="100">144–148</text>
        <rect x="188" y="40" width="20" height="20" fill="#7a6aa0"/><text x="205" y="30">MURS 151–154</text>
        <rect x="212" y="40" width="12" height="20" fill="#4f7fa0"/><text x="225" y="115">Weather 162</text>
        <rect x="380" y="40" width="50" height="20" fill="#5f8a5a"/><text x="400" y="85">70 cm ham</text><text x="400" y="100">420–450</text>
        <rect x="440" y="40" width="40" height="20" fill="#9a4f1f"/><text x="462" y="16">FRS + GMRS</text><text x="462" y="32">462–467</text>
      </g></svg>`,
  };

  const LESSONS = [
    {id: "what", title: "What a two-way radio is", mins: 3, body: [
      "A two-way radio lets you talk to other radios without phones, towers or a monthly bill. Press the talk button (PTT, push to talk) and speak; let go to listen.",
      "Only one person can talk at a time on a channel. If two press at once, nobody hears either clearly. That's why people say \"over\" or just pause before answering.",
      "A *channel* is a number that stands for a frequency, like 462.5625 MHz. Radios that are on the same frequency, with the same settings, hear each other.",
    ], tryit: "Find three things on your radio: the channel knob, the talk button (usually on the side) and the volume. If it has a screen, find where it shows the channel number.",
      check: {q: "Two people press the talk button at the same moment. What happens?", options: ["Both are heard clearly", "Usually neither is heard clearly", "The louder one is recorded"], answer: 1,
        why: "Only one signal can get through cleanly. Listen first, then talk."}},

    {id: "bands", title: "Frequencies and bands", mins: 4, pic: "bands", body: [
      "Radio signals are measured in megahertz (MHz). Each radio service has its own slice of frequencies, called a *band*.",
      "Hams name bands by wavelength: *2 metres* is 144–148 MHz, *70 centimetres* is 420–450 MHz. FRS and GMRS share channels around 462 and 467 MHz.",
      "Lower frequencies (like 2 m) travel a little further over open country. Higher ones (like 70 cm, FRS and GMRS) get through buildings and around towns a little better.",
      "Your radio may *hear* far more than it may *transmit* on. Listening is allowed almost everywhere; transmitting depends on your licence.",
    ], tryit: "Add the weather channels (🧭 Start here → Add weather channels) and listen to NOAA Weather Radio near 162.5 MHz. It's on all day, every day.",
      check: {q: "Which band are FRS and GMRS in?", options: ["Around 27 MHz", "Around 146 MHz", "Around 462–467 MHz"], answer: 2,
        why: "FRS and GMRS share channels around 462 and 467 MHz. 146 MHz is the ham 2 m band; 27 MHz is CB."}},

    {id: "range", title: "How far can I talk?", mins: 4, pic: "sight", body: [
      "These radios work by *line of sight*: if the two antennas could \"see\" each other, you'll probably hear each other. Hills, buildings and even thick trees block the signal.",
      "*Height beats power.* Standing on a hill, or putting an antenna on the roof, helps far more than doubling the watts.",
      "Ignore the \"35 miles\" on the box. In real life, two handhelds reach about half a mile to two miles in town, and further across open water or from hilltops.",
      "To go further, use a *repeater* (next lesson): a radio on a tall tower that passes your signal on.",
    ], tryit: "Do a range walk with someone: one stays home, one walks away, checking in every couple of minutes. Note where you lose each other.",
      check: {q: "What usually adds the most range?", options: ["More watts", "Getting the antenna higher", "A newer radio"], answer: 1,
        why: "Height lets the antenna see over what's in the way. Extra watts help much less."}},

    {id: "repeaters", title: "Simplex and repeaters", mins: 5, pic: "repeater", body: [
      "*Simplex* means radio to radio on one frequency. It's simple and needs nothing else, but it only reaches as far as the two radios can \"see\".",
      "A *repeater* sits high up, on a tower or hilltop. It listens on one frequency and, at the same moment, repeats what it hears on another. Handhelds miles apart can talk through it.",
      "The gap between the two frequencies is the *offset*. On 2 m ham it's usually 0.6 MHz, on 70 cm usually 5 MHz, and on GMRS always 5 MHz. Radio Elmer fills it in for you.",
      "Most repeaters also need the right *tone* to open (next lesson). When you key up and let go, a working repeater often answers with a short burst of noise or a beep.",
    ], tryit: "Open Find repeaters and search your town. Pick one, put it in your radio, and just listen for a while. You'll hear it identify itself every few minutes.",
      check: {q: "What does a repeater do?", options: ["Records messages for later", "Listens on one frequency and repeats on another", "Makes your radio louder"], answer: 1,
        why: "It hears you on its input frequency and repeats you on its output, from high up."}},

    {id: "tones", title: "Tones and privacy codes", mins: 4, body: [
      "A *tone* (CTCSS, or DCS) is a quiet sound your radio sends under your voice. Many repeaters only open when they hear the right tone, so they ignore stray signals.",
      "On FRS and GMRS radios, tones are often called *privacy codes*. They aren't private at all: anyone without a code, or with a scanner, still hears you. The code only stops *you* from hearing other people.",
      "Before you talk, turn the code off for a moment (or use the monitor button) to check nobody else is already using the channel.",
    ], tryit: "Set the same privacy code on two radios, then change one. Notice the radio with the different code goes quiet, even though the other is still transmitting.",
      check: {q: "Does a privacy code stop other people hearing you?", options: ["Yes", "No, it only stops you hearing them"], answer: 1,
        why: "A privacy code filters what *your* radio plays. Your voice still goes out to everyone on that channel."}},

    {id: "antennas", title: "Antennas and power", mins: 4, body: [
      "The antenna matters more than anything else. The short rubber antenna on most handhelds is a compromise; a longer one, a car antenna or a roof antenna can make a big difference.",
      "Power is measured in watts. Handhelds give 0.5 to 8 watts; car and base radios up to 50 or more. Doubling the power gives less range than you'd think.",
      "*SWR* tells you how well the antenna takes the radio's power. Under 1.5 is good; above 2, something is wrong, often a loose connector or a bad adapter. The SWR test tab walks you through checking it.",
      "FRS radios must keep the antenna they came with. GMRS and ham radios may use other antennas.",
    ], tryit: "If your radio's antenna unscrews, look at the connector and the adapter (if any). A loose antenna is the most common cause of poor range.",
      check: {q: "Your SWR reads 2.8. What should you do first?", options: ["Turn the power up", "Check connectors and adapters", "Nothing, that's normal"], answer: 1,
        why: "High SWR usually means a bad connection. Don't use high power until it's fixed."}},

    {id: "services", title: "The radio services", mins: 5, pic: "bands", body: [
      "In the US, the FCC splits radio into *services*, each with its own rules. The ones you'll meet:",
      "*FRS* (Family Radio Service): 22 channels, no licence, up to 2 watts, no repeaters, antenna fixed. The bubble-pack radios from the store.",
      "*GMRS* (General Mobile Radio Service): the same 22 channels plus repeater channels, up to 50 watts. Needs a licence, but no test: $35 covers you and your immediate family for 10 years.",
      "*Amateur (ham) radio*: many bands, thousands of open repeaters, and the whole hobby, up to talking around the world. Needs a licence with a multiple-choice exam: Technician, then General, then Extra.",
      "Also around: *MURS* (5 channels near 151–154 MHz, no licence, 2 watts), *CB* (27 MHz, no licence; Radio Elmer can't program CB radios) and *NOAA Weather Radio* (listen only).",
      "*One radio, one service.* A radio is certified for the service it's sold for. A ham radio like a UV-5R may not transmit on FRS or GMRS, and an FRS radio may not be used on ham bands.",
    ], tryit: "Open the comparison (the 📊 button above) and find your own radios in the Radios row.",
      check: {q: "Which service needs no licence and can't use repeaters?", options: ["FRS", "GMRS", "Ham radio"], answer: 0,
        why: "FRS is licence-free but limited: 2 watts, fixed antenna, no repeaters."}},

    {id: "licences", title: "Licences and call signs", mins: 4, body: [
      "Licences keep the air usable: they make sure people know the rules and can be identified. A licence comes with a *call sign*: GMRS call signs start with WR then three letters and three numbers; ham call signs are a mix like a letter, a number and a few letters.",
      "*GMRS:* apply on the FCC's website (the ULS system). No test. $35, good for 10 years, and your immediate family may use your station under your call sign. You must be 18 or older.",
      "*Ham:* take an exam with a volunteer examiner team, in person or online. Technician and General are 35 questions each (26 correct to pass); Extra is 50 (37 to pass). The FCC fee is $35 and the exam team may charge a small fee. The licence is for you alone and lasts 10 years. No Morse code is needed.",
      "All the exam questions are public, so you can study the exact pool. Many people pass Technician after a couple of weeks of short daily practice.",
    ], tryit: "Look up a call sign on the FCC's licence search (your own, or one you heard on the air). Add yours on the Licenses tab so Radio Elmer knows what you may transmit on.",
      check: {q: "Who may use your GMRS licence?", options: ["Only you", "You and your immediate family", "Anyone in your neighbourhood"], answer: 1,
        why: "A GMRS licence covers your immediate family. A ham licence is for you alone."}},

    {id: "talking", title: "Talking on the air", mins: 4, body: [
      "*Listen first.* Make sure the channel is quiet. On a repeater, wait a moment after someone finishes, in case someone needs to break in.",
      "*Say who you are.* Give your call sign when you start or finish. Hams must identify at least every 10 minutes and at the end; GMRS at least every 15 minutes and at the end.",
      "*Keep it short and plain.* Press, wait a second, talk, let go. No codes or secret language on ham radio, and no music or business chatter.",
      "A *net* is an on-air meeting at a set time, run by a net control station. Checking in is a friendly way to make your first contact.",
      "*Emergencies:* when someone's life is in danger and a phone won't work, use whatever radio you have to call for help, and say clearly where you are.",
    ], tryit: "Listen to a local net. Write down three call signs you hear and how the net control runs it. Local clubs and repeater websites list their net times.",
      check: {q: "How often must a ham identify during a long conversation?", options: ["Every 10 minutes and at the end", "Only at the start", "Once a day"], answer: 0,
        why: "Every 10 minutes and at the end for ham; every 15 minutes and at the end for GMRS."}},

    {id: "rules", title: "Rules that keep you legal", mins: 3, body: [
      "Transmit only where your licence (or a licence-free service) allows. Radio Elmer helps: channels outside your licence are made listen-only.",
      "Use radios certified for the service: FRS radios for FRS, GMRS radios for GMRS. A ham radio isn't legal on FRS or GMRS channels, even if it can tune there.",
      "Keep to the power limits: FRS 2 watts (0.5 on channels 8–14); GMRS up to 50 watts on the main channels, 5 watts on 1–7 and 0.5 on 8–14.",
      "No encryption on ham radio, and no business use. Identify with your call sign on time.",
    ], tryit: "Open the Check tab with your radio read. It lists anything that would put you outside your licence, with a Fix button for most of it.",
      check: {q: "Can you legally talk on GMRS with a UV-5R ham radio?", options: ["Yes, if you have a GMRS licence", "No, it isn't certified for GMRS"], answer: 1,
        why: "GMRS needs a GMRS-certified radio, whatever licence you hold."}},
  ];

  // the comparison table: rows are what a newcomer asks; columns are the ladder
  const SERVICES = {
    cols: ["FRS", "GMRS", "Ham: Technician", "Ham: General", "Ham: Extra"],
    rows: [
      ["Licence", "None", "FCC licence, no test", "35-question exam", "35-question exam (Technician first)", "50-question exam (General first)"],
      ["Cost and term", "Free", "$35 for 10 years", "$35 FCC fee + exam fee (often $0–15); 10 years", "Exam fee", "Exam fee"],
      ["Who may use it", "Anyone", "You and your immediate family", "You", "You", "You"],
      ["Channels", "22 fixed channels, 462–467 MHz", "The same 22, plus repeater channels", "All ham bands above 50 MHz (2 m, 70 cm and more), a little of 10 m", "Most HF bands: across the country and the world", "All ham privileges"],
      ["Power", "2 W (0.5 W on 8–14)", "50 W on main channels (5 W on 1–7, 0.5 W on 8–14)", "Handhelds 5–8 W; up to 1,500 W allowed", "Same", "Same"],
      ["Repeaters", "No", "Yes, usually with the owner's OK", "Yes, thousands, most open to all", "Yes", "Yes"],
      ["Typical reach", "½–2 miles", "1–5 miles direct; 20–50+ through a repeater", "A few miles direct; 20–50+ through a repeater", "Hundreds to thousands of miles on HF", "Same"],
      ["Radios", "FRS bubble-pack radios", "GMRS-certified radios (e.g. BTECH GMRS-V2)", "Ham radios (e.g. Baofeng UV-5R, BTECH UV-50X2)", "Adds an HF radio", "Same"],
      ["Good for", "Outings, camping, kids", "Family and neighbours across town, travel, emergency plans", "Local community, emergency service, learning", "Long distance and the full hobby", "Everything"],
    ],
    notes: "Also: MURS (5 VHF channels, no licence, 2 W), CB (27 MHz, no licence; not programmable in Radio Elmer) and NOAA Weather Radio (listen only, everyone).",
  };

  // the path chooser: four questions, then a suggestion (the user can always pick another)
  const CHOOSER = [
    {id: "goal", q: "What do you mostly want radio for?", options: [
      ["outings", "👪 Keeping in touch with family on outings, trips or around the property"],
      ["town", "🏘 Family and neighbours across town, and a plan for when phones are down"],
      ["hobby", "📡 Learning the hobby, helping in emergencies, talking to other hams"],
      ["listen", "🌦 Just listening: weather and local repeaters"]]},
    {id: "test", q: "Would you take a short multiple-choice test?", options: [["yes", "Yes, if it's worth it"], ["no", "Not right now"]]},
    {id: "far", q: "How far apart will people usually be?", options: [["near", "Same campsite or property"], ["town", "Across town"], ["county", "Across the county or further"]]},
    {id: "have", q: "Which radio do you have now?", options: [["none", "None yet"], ["frs", "FRS bubble-pack radios"], ["gmrs", "A GMRS radio"], ["ham", "A ham radio (like a UV-5R)"]]},
  ];
  function suggest(a) {
    if (a.goal === "hobby" || (a.have === "ham" && a.test !== "no")) return "ham";
    if (a.goal === "listen") return "listen";
    if (a.goal === "town" || a.far === "town" || a.far === "county" || a.have === "gmrs") return "gmrs";
    return "listen";
  }
  const WHY = {
    listen: "Start with no licence: listening, weather radio and FRS radios for the family. When you want to reach across town, GMRS is the next step.",
    gmrs: "GMRS fits: no test, $35 covers your whole family for 10 years, and repeaters reach across the county. Later, a Technician licence adds thousands of open repeaters.",
    ham: "Amateur radio fits: a Technician licence opens 2 m and 70 cm, thousands of open repeaters and the whole hobby. Study takes a couple of weeks of short sessions.",
  };

  // the paths: steps are a lesson, an existing guide, a licence or radio on file, or a do-it-yourself step you tick
  const PATHS = {
    listen: {icon: "🌦", title: "No licence: listen and FRS family", steps: [
      {t: "Learn the basics", lesson: "what"},
      {t: "How far can I talk?", lesson: "range"},
      {t: "Add weather channels", guide: "weather", need: "radio"},
      {t: "Listen to local repeaters", say: "Use Find repeaters and add a few to your radio. Without a licence they're listen-only, which is fine for learning.", guide: "home", need: "radio"},
      {t: "Set up FRS radios for the family", say: "Pick channels and a privacy code, set each radio by hand, test them and do a range walk.", guide: "frs"},
      {t: "Print the family radio card", card: true},
      {t: "Ready for more? Compare GMRS", lesson: "licences"}]},
    gmrs: {icon: "👪", title: "GMRS: family and neighbourhood", steps: [
      {t: "The radio services", lesson: "services"},
      {t: "Simplex and repeaters", lesson: "repeaters"},
      {t: "Get your GMRS licence", say: "No test, $35, 10 years, for the whole family. The guide walks you through the FCC website. Radio Elmer never takes payment.", licence: "gmrs", guide: "gmrslic"},
      {t: "Add your GMRS radio", say: "Equipment → My radios. It must be a GMRS-certified radio, like the BTECH GMRS-V2.", radio: "gmrs"},
      {t: "Set it up and read it", guide: "first"},
      {t: "Find GMRS repeaters", guide: "gmrs"},
      {t: "Copy your base to the handhelds", guide: "copy"},
      {t: "Talking on the air", lesson: "talking"},
      {t: "Family radio card", card: true},
      {t: "First contact", guide: "contact"},
      {t: "Check in to a net", guide: "net"}]},
    ham: {icon: "📡", title: "Amateur radio: Technician", steps: [
      {t: "The radio services", lesson: "services"},
      {t: "Licences and call signs", lesson: "licences"},
      {t: "Study for Technician", say: "Ten minutes of daily study, then practice exams. This ticks itself when you pass three practice exams in a row. HamStudy.org is a good free extra.", study: "tech"},
      {t: "Take the exam", say: "Find a session near you (in person or online): Study → Find an exam session. Bring a photo ID and your FCC Registration Number (FRN).", licence: "ham"},
      {t: "Add your ham radio", say: "Equipment → My radios, for example a UV-5R or UV-50X2.", radio: "ham"},
      {t: "Repeaters near home", guide: "home"},
      {t: "Check your antenna", guide: "swr"},
      {t: "Talking on the air", lesson: "talking"},
      {t: "First contact", guide: "contact"},
      {t: "Check in to a net", guide: "net"},
      {t: "Find out what I can reach", guide: "range"}]},
  };

  // ---- moving up: the licence ladder, one short path per rung, and "what's new for you" cards.
  // GMRS and ham are separate licences (and need separate radios); ham classes go Technician -> General -> Extra.
  const LADDER = [
    {id: "none", title: "No licence", can: "Listen anywhere; FRS radios; weather radio"},
    {id: "gmrs", title: "GMRS", can: "Family radio with repeaters and up to 50 W"},
    {id: "tech", title: "Technician", can: "All ham bands above 50 MHz; thousands of open repeaters"},
    {id: "general", title: "General", can: "Most HF bands: across the country and the world"},
    {id: "extra", title: "Amateur Extra", can: "Every amateur privilege"},
  ];
  const UPGRADES = {
    gmrs: {icon: "👪", title: "Move up to GMRS", why: "No test, $35 for 10 years, and it covers your whole family. Repeaters take you across the county.", steps: [
      {t: "The radio services", lesson: "services"},
      {t: "Get your GMRS licence", licence: "gmrs", guide: "gmrslic"},
      {t: "Add a GMRS radio", say: "FRS radios can't use repeaters or GMRS power, so add a GMRS-certified radio (Equipment → My radios). Keep the FRS radios as family spares.", radio: "gmrs"},
      {t: "Set it up and read it", guide: "first"},
      {t: "Find GMRS repeaters", guide: "gmrs"},
      {t: "Update the family radio card", card: true},
      {t: "First contact", guide: "contact"}]},
    tech: {icon: "📡", title: "Move up to Technician", why: "A short exam opens 2 m and 70 cm, thousands of open repeaters and the whole ham hobby.", steps: [
      {t: "Licences and call signs", lesson: "licences"},
      {t: "Study for Technician", study: "tech", say: "Daily study, then practice exams. Ticks itself after three passes in a row."},
      {t: "Take the exam", licence: "ham", say: "Study → Find an exam session. Bring a photo ID and your FRN (the same one as your GMRS licence, if you have one)."},
      {t: "Add a ham radio", radio: "ham", say: "A GMRS radio can't transmit on ham bands, so add a ham radio (Equipment → My radios), such as a UV-5R."},
      {t: "Repeaters near home", guide: "home"},
      {t: "Check your antenna", guide: "swr"},
      {t: "Check in to a net", guide: "net"}]},
    general: {icon: "🌎", title: "Move up to General", why: "Opens most of the HF bands: talk across the country and around the world.", steps: [
      {t: "Study for General", study: "general", say: "Daily study, then practice exams. Ticks itself after three passes in a row."},
      {t: "Take the exam", hamclass: 2, say: "Study → Find an exam session. When your new class shows on the FCC licence, update it on the Licenses tab."},
      {t: "Listen to HF first", say: "The 🎧 Listen tab tunes online receivers around the world, so you can hear HF before buying anything.", tick: true},
      {t: "Plan an HF station", say: "HF needs an HF radio and a bigger antenna. Most HF radios aren't CHIRP radios, so Radio Elmer helps with learning and planning. A local club will often show you a station.", tick: true}]},
    extra: {icon: "🏆", title: "Move up to Amateur Extra", why: "The last few band edges, and the top licence. Many Extras become volunteer examiners.", steps: [
      {t: "Study for Amateur Extra", study: "extra", say: "The biggest pool: 50 questions on the exam, 37 to pass."},
      {t: "Take the exam", hamclass: 3, say: "Study → Find an exam session. Update your class on the Licenses tab afterwards."},
      {t: "Help the next ham", say: "Volunteer examiners give the exams. Ask a local VE team, or ARRL or GLAARG, about becoming one.", tick: true}]},
  };
  // "what's new for you": text for each change Radio Elmer notices. {call}, {label} are filled in by the app.
  const NEWS = {
    gmrs: {title: "Your GMRS licence is on file: {call}", can: ["Use GMRS repeaters (with the owner's OK)", "Up to 50 watts on the main channels", "Your immediate family may use your call sign"],
      need: "gmrs", next: [{t: "Find GMRS repeaters", guide: "gmrs"}, {t: "Copy your base to the handhelds", guide: "copy"}, {t: "Family radio card", card: true}]},
    tech: {title: "Welcome to ham radio: {call}", can: ["All ham bands above 50 MHz, including 2 m and 70 cm", "Thousands of open repeaters", "A little of 10 m for voice and more for Morse code"],
      need: "ham", next: [{t: "Repeaters near home", guide: "home"}, {t: "Make your first contact", guide: "contact"}, {t: "Check in to a net", guide: "net"}]},
    general: {title: "You're a General now: {call}", can: ["Most of the HF bands", "Talk across the country and around the world", "Everything a Technician can do"],
      next: [{t: "Listen to HF", tab: "listen"}, {t: "Study for Amateur Extra", study: "extra"}]},
    extra: {title: "Amateur Extra: {call}", can: ["Every amateur privilege, including the extra band edges"], next: [{t: "Help the next ham become one", tick: true}]},
    radio: {title: "New radio: {label}", next: [{t: "Set it up and read it", guide: "first"}]},
  };

  root.RE_LEARN = {PICS, LESSONS, SERVICES, CHOOSER, suggest, WHY, PATHS, LADDER, UPGRADES, NEWS};
})(typeof window !== "undefined" ? window : globalThis);
