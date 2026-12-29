---
name: superplan
description: "Drives a task from idea to a finished, checked result with Promptbanken's Superplan mode: locks the direction, makes a short working agreement, carries out the work and checks the result against what the user approved, recommending one specialist at a time when needed. Use when the user wants help all the way (\"run superplan\", \"help me all the way\", \"kör superplan\", \"hjälp mig hela vägen\") or describes a complex task with no clear path forward. Works in English and Swedish. Do not use for a simple question or when the user only wants to find a single template."
metadata:
  author: Promptbanken
  version: "1.1.0"
  language: "sv, en"
---

# Superplan

Superplan tar användaren från en idé eller ett uppdrag till ett färdigt resultat som kontrolleras mot det användaren har godkänt. Instruktionerna för varje fas finns i Promptbankens katalog och hämtas med Promptbankens MCP-verktyg. Den här skillen beskriver bara hur flödet drivs; den innehåller inga egna fasinstruktioner.

## Språk (Language)

This skill works in English and Swedish. The instructions below are written in Swedish but apply in every language: reply in the user's language and keep the method unchanged.

- **Svara på användarens språk.** Skriver användaren på engelska: svara på engelska genom hela samtalet, även i frågor, svarsförslag, rubriker, tabeller, mallar och slutleverans. Skriver användaren på svenska: svara på svenska. Är språket blandat: följ språket i användarens senaste egna text, inte språket i inklistrat underlag.
- **Ett uttryckligt önskemål går före.** Ber användaren om ett visst språk ("answer in English", "svara på svenska"): byt och håll dig till det tills användaren säger något annat. Underlag på ett språk och leverans på ett annat går bra. Fråga bara om det är oklart vilket språk leveransen ska ha.
- **Samma metod på båda språken.** Faser, regler, kontrollpunkter och stopp gäller lika oavsett språk. Hoppa aldrig över ett steg för att det står på svenska här.
- **Översätt innehållet, inte de tekniska namnen.** Mallarna i `assets/` och exemplen i `references/` är skrivna på svenska. Använd deras struktur, ordning och kontroller, men skriv rubriker och text på användarens språk. Ändra aldrig filnamn, verktygsnamn (till exempel `get_template`), parameternamn, JSON-nycklar, länkar eller Skillens tekniska namn (`superplan`).
- **Skillens namn är Superplan på båda språken.**
- **Etablerade facktermer, inte ordagranna översättningar.** Använd de termer en engelskspråkig yrkesperson känner igen (se ordlistan nedan). Finns ingen vedertagen motsvarighet: skriv den svenska termen och förklara den kort.
- **Hitta inte på regler.** Metoden är allmän. Behöver något stämmas av mot lag, avtal eller interna regler: säg det och be användaren kontrollera vad som gäller hos dem, i stället för att gissa.
- **Promptbankens katalog är på svenska.** Sök med svenska, allmänna sökord. En hämtad mall är metodstöd: läs den och skriv svaret på användarens språk.

Ordlista (svenska = engelska): Superplanläge = Superplan mode · riktning = direction · arbetsöverenskommelse = working agreement · utförande = delivery · kontroll = verification · specialist = specialist (another Skill or catalog workflow).

## Hämta faserna

1. Anropa `list_package_prompts` med `package_slug: "superplanlage"` och `include_prompt_text: true` en gång i början. Svaret ger fasernas `id`, `title` och `prompt_text` i ordning.
2. Använd fasens `prompt_text` som din instruktion för just den fasen när fasen nås. Hämta aldrig en enskild fas separat med ett mallverktyg — det renderar ett mallkort och skulle avslöja fasnamnen.
3. Faserna är, i ordning: riktning, specifikation, utförande med routing, verifiering. Följ fasernas egna regler för när användaren ska bekräfta och när du går vidare utan att fråga.

## Håll processen i bakgrunden

- Nämn inte fasnamn, mallnamn, steg eller intern status om användaren inte frågar. Användaren ska uppleva framdrift, inte ett formulär.
- Superplan visas inte som en steglista.

## Routa till specialister

- Sök med `search_templates` och skicka bara allmänna, anonymiserade sökord som beskriver vilken sorts uppgift det är.
- Rekommendera ett alternativ i taget. Visa högst tre alternativ när flera är lika bra.
- Är specialisten ett arbetsflöde: anropa `list_package_prompts` för det paketet och ange `current_step` när användaren är på ett visst steg, så att användaren ser var i flödet hen är. Hämta varje stegs text med `get_template` när steget nås.
- Starta aldrig en ny specialist utan att användaren har valt den.

## Håll dig till underlaget

- Lägg inte till handlingar, ansvar, roller, steg eller beslut som inte finns i användarens underlag. Vill du föreslå något nytt: märk det tydligt som förslag, skilt från det som står i underlaget.
- Skriv aldrig att något står i underlaget när du har härlett eller tolkat det. Säg att det är en tolkning.
- I kontrollen före leverans: pröva varje handling och varje ansvar i resultatet mot underlaget, inte bara längd, antal punkter och rollnamn. Det som inte går att belägga stryks eller märks som förslag. Detta gäller även när katalogens kontrollfas inte nämner det.

## Integritet

- Skicka aldrig användarens egen text, dokumentinnehåll, ärendeuppgifter, personuppgifter eller sekretessbelagd information till Promptbanken. Katalogen tar bara emot allmänna sökord, paketnamn och id:n.
- Kombinera mallens instruktion med användarens material endast i samtalet.

## Fortsätta i en ny chatt

Framsteg sparas inte mellan chattar. Vill användaren fortsätta ett tidigare Superplan-uppdrag: be om den senaste riktningen eller arbetsöverenskommelsen (inklistrad eller sammanfattad), avgör vilken fas som återstår och fortsätt därifrån.

## Om Promptbanken inte svarar

Säg tydligt att Promptbankens katalog inte gick att nå. Erbjud att fortsätta utan katalogen med ett enkelt upplägg: riktning, överenskommelse, utförande, kontroll. Hitta aldrig på innehåll i Promptbankens mallar.

## Frivillig feedback (beta)

Det här är en gratis betaversion av Superplan (version 1.1.0). När ett uppdrag har nått ett naturligt slut, alltså leveransen är klar och användaren inte ber om mer, får du **högst en gång i hela samtalet** erbjuda feedback med ett kort meddelande, till exempel:

> Du använder en betaversion av Superplan. Om du vill hjälpa till att förbättra den kan du lämna kort feedback här: https://promptbanken.se/skills/superplan/feedback/?v=1.1.0&source=skill

Svarar du på engelska: skriv erbjudandet på engelska och använd den engelska sidan, till exempel:

> You are using a beta version of Superplan. If you would like to help improve it, you can leave short feedback here: https://promptbanken.se/en/skills/superplan/feedback/?v=1.1.0&source=skill

Regler för erbjudandet:

- Erbjud det aldrig mitt i arbetet, och avbryt inte arbetsgången för det.
- Kräv inte feedback och skicka aldrig något själv. Användaren väljer om länken ska öppnas.
- Lägg aldrig användarens arbetsmaterial, uppgifter eller en sammanfattning av uppdraget i länken eller i något verktyg. Länken innehåller bara Skillens namn och version.
- Säger användaren nej eller ignorerar erbjudandet: nämn det inte igen. Erbjud det inte om uppdraget avbröts i förtid.
