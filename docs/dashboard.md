# Dashboard design

## Audience and job

Colleagues and supervisors without a data-science background. The dashboard answers, in this order:

1. What will tomorrow's high be, and how sure are we? (*Forecasts*)
2. Can the forecast be trusted? (*Accuracy*, and each city's page)
3. Does it beat the crowd? (*Paper bets*, and "Against the crowd")
4. Is the data flowing? (*Data pipeline*)

## Principles

- **Plain words first, numbers second.** Every chart has a sentence saying what it shows ("When we say
  30%, does it happen 30% of the time?"). Technical terms (CRPS, log loss) appear only next to an
  explanation.
- **One visual language for "us" and "them".** Orange always means our model, blue always means the
  crowd, dark ink means what actually happened. The two colours pass colour-blindness checks, and are
  never the only cue: the crowd is drawn as a line, our model as a bar.
- **Show uncertainty, don't hide it.** Forecasts come with a likely range; charts show the 80% band;
  the reliability chart shows whether probabilities can be taken at face value.
- **Only honest comparisons.** The forecast-versus-actual chart uses only predictions made without
  knowing the answer (live forecasts, or holdout days the model wasn't trained on).
- **Works on a phone.** Single column below 560 px, scrollable navigation, touch tooltips.

## Signature element

The forecast card's probability strip: one column per market range, an orange bar for our probability
and a blue tick for the market's. Agreement and disagreement are visible at a glance, before reading
any number.

## Implementation

FastAPI renders pages server-side with Jinja2 templates; small dependency-free SVG charts
(`highcast/web/static/charts.js`) add hover tooltips. No build step, so the same Python environment runs
the worker and the dashboard. An optional password protects the site with a signed session cookie.
