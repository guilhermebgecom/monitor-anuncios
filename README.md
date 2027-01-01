# Monitor de anúncios — Meta Ad Library

Coleta todo dia os **150 anúncios de maior impressão** de cada loja e de cada **palavra-chave** listada em `lojas.json` (via API da ScrapeCreators), agrupa por produto e publica uma **planilha interativa** no GitHub Pages:

- **Produtos anunciados:** criativo, produto, loja, anúncios ativos, variação, anúncio mais antigo (dias), monitorando desde, sinal de escala e o botão **Anúncios** (abre os links da Biblioteca de Anúncios daquele produto, ranqueados por posição em impressões ou por duplicações).
- **Evolução:** só os produtos em aumento rápido (possível início de escala), com gráfico por produto: linha verde quando sobe, vermelha quando cai; passe o mouse para ver os valores de cada dia.

Roda sozinho no **GitHub Actions** (todo dia às 07:23 de Brasília) e salva tudo neste repositório.

## O que fica no repositório

| Caminho | O que é |
|---|---|
| `lojas.json` | Lista de lojas monitoradas (edite aqui) |
| `mercado.json` | Nichos da aba Mercado por segmento |
| `dados/mercado.db` | Histórico das varreduras de mercado |
| Planilha interativa | `https://SEU_USUARIO.github.io/monitor-anuncios/` (atualizada a cada coleta) |
| `relatorios/ultimo.md` | Resumo curto da coleta mais recente (com o link da planilha) |
| `relatorios/AAAA-MM-DD.md` | Relatório de cada dia |
| `relatorios/csv/` | `produtos.csv` (situação atual), `historico.csv` (produto × dia), `anuncios.csv` (anúncios ativos) |
| `criativos/<loja>/<id>.jpg` | Miniatura da capa de cada anúncio (imagem ou quadro inicial do vídeo), salva no dia em que o anúncio aparece |
| `dados/monitor.db` | Histórico completo (SQLite) — não apague |
| `scripts/` | Código do monitor |
| `.github/workflows/monitor.yml` | Agendamento diário |

## Configuração (uma vez)

1. **Créditos da ScrapeCreators:** em https://app.scrapecreators.com compre o pacote de créditos (US$ 47 = 25 mil créditos, não expiram) e copie sua API key.
2. **Crie um repositório privado** no GitHub (ex.: `monitor-anuncios`) e suba todos os arquivos desta pasta, **incluindo a pasta oculta `.github`**.
   - Pelo terminal, dentro desta pasta:
     ```bash
     git init -b main
     git add -A
     git commit -m "Monitor de anúncios"
     git remote add origin https://github.com/SEU_USUARIO/monitor-anuncios.git
     git push -u origin main
     ```
   - Pelo site: "Add file → Upload files" e arraste o conteúdo da pasta. Se a pasta `.github` não subir (alguns sistemas escondem pastas que começam com ponto), use "Add file → Create new file", digite o nome `.github/workflows/monitor.yml` e cole o conteúdo do arquivo.
3. **Guarde a chave como secret:** no repositório, *Settings → Secrets and variables → Actions → New repository secret*.
   - Name: `SCRAPECREATORS_API_KEY`
   - Secret: sua API key
4. **Permissão de escrita:** *Settings → Actions → General → Workflow permissions* → marque **Read and write permissions** → *Save*. (Necessário para o robô salvar o histórico.)
5. **Ativar o GitHub Pages (para a planilha):** *Settings → Pages → Build and deployment → Source* → escolha **GitHub Actions**. O GitHub Pages exige repositório **público** ou plano **GitHub Pro**. Atenção: o link da planilha é público (qualquer pessoa com o link vê), mas não aparece em buscadores.
6. **Primeira coleta:** aba *Actions* → **Monitor de anúncios** → **Run workflow**. Em poucos minutos aparece um commit "Coleta AAAA-MM-DD" e o relatório em `relatorios/ultimo.md`. O resumo também aparece na própria página da execução.

A partir daí roda sozinho todo dia. As comparações (escalando, novos, pausados) começam na segunda coleta.

## Mercado (estudo de nichos por segmento)

A aba **Mercado** de cada segmento mostra, para cada nicho e país, quantos anúncios ativos a Biblioteca tem para o termo, quantas lojas aparecem na amostra, a % de anúncios de lojas 🛒 dropshipping e quantos produtos estão 🚀 escalando. Na Europa, a visão padrão é uma matriz **nichos × países**. Clique num nicho para ver o gráfico da evolução, as principais lojas e produtos, e o botão **Ver os produtos** (abre a lista completa na aba Produtos anunciados).

**Configuração:** `mercado.json`
- Cada segmento tem a sua lista em `segmentos.<id>.nichos` (EUA e Europa; na Europa, cada país com o seu termo e os seus nichos).
- `base` (opcional): nichos comuns com o termo de cada país, para segmentos com `"usar_base": true`. Hoje nenhum segmento usa.
- `segmentos.<id>.nichos`: nichos próprios do segmento. Um nicho próprio só é buscado nos países que têm termo nele.
- `segmentos.<id>.paises_sem_base` (opcional): países onde a `base` não vale, num segmento que usa a base.
- **Teste de termos:** o workflow "Teste de termos" roda as buscas de um arquivo da pasta `testes/` com a chave do monitor, num banco separado (não mexe em `dados/`, no painel nem na varredura). O resumo por busca (total, % dropshipping, lojas dropshipping e lojas novas) sai no log e no resumo da execução.
- Para incluir um nicho, acrescente uma linha `{"nome": "...", "termos": {"US": "..."}}`. Sem termo para um país, aquele país é pulado.

**Quando roda:** **toda segunda-feira**, logo depois da coleta diária das 07:23 (todos os nichos de todos os segmentos na mesma janela). O dia fica em `"dia_semana"` no `mercado.json`.

**Falhas:** uma busca que falha (erro da API) ou volta vazia de forma suspeita é repetida automaticamente uma vez, 2 minutos depois, no fim da varredura. Se ainda falhar, os disparos reserva do mesmo dia (e do dia seguinte, se o GitHub atrasar) repetem **só as buscas que falharam**, sem varrer o segmento de novo nem reconsultar o total das lojas candidatas. O resumo da execução no GitHub lista as buscas que ficaram sem dados.
- **Duas etapas:** a coleta diária das lojas é publicada primeiro (planilha atualizada em ~5–10 min); só depois começa a varredura de mercado, que leva mais tempo e republica a planilha com a aba Mercado ao terminar. Assim a varredura nunca atrasa o monitor diário, e se ela falhar a coleta do dia já está salva.
- 1ª varredura de cada nicho: **150 anúncios**; as seguintes: **100**. Nicho novo espera a próxima segunda e entra com 150.
- Nas comparações entre varreduras, conta só o top 100 de cada uma (a 1ª, com 150, não distorce a evolução).
- **🔭 Varrer agora** (na aba Mercado) faz uma varredura extra do segmento na hora; a automática de segunda continua igual. Se uma segunda falhar (ex.: créditos esgotados), não há repescagem automática: use o Varrer agora. Também dá para rodar pelo Actions: *Run workflow* → campo `mercado` = `europa` (ou `todos`). Para refazer só uma busca (ex.: uma que falhou): na planilha, abra o nicho e clique em **🔭 Varrer só esta busca**; ou no Actions, campo `mercado` = `eua:kitchen gadgets` (segmento:termo). Roda sem a coleta diária e custa ~8 créditos (13 se for a 1ª vez).

**Custo aproximado por varredura** (1 crédito por chamada; 150 anúncios ≈ 13 chamadas, 100 ≈ 8):

| Segmento | Buscas | 1ª (150) | Seguintes (100) |
|---|---|---|---|
| Europa | 80 | ~1.040 | ~640 |
| EUA | 16 | ~210 | ~130 |
| Brasil | 16 | ~210 | ~130 |
| Fixora | 12 | ~160 | ~100 |
| **Total** | **124** | **~1.610** | **~1.000** (≈ 4.300/mês) |

**Perfil 🛒 em dois níveis:** **🛒 Dropshipping (sinais fortes)** exige indícios reais (funil/advertorial, produto vendido por outras lojas, várias páginas, página de produto de loja virtual — Shopify `/products/`, Nuvemshop/Yampi `/produtos/` — botão de compra, copy de oferta). O resto sem sinais de marca/marketplace vira **🛍️ Provável dropshipping**. O "% dropshipping" e as "principais lojas" do Mercado usam só o nível forte.

**Ordenar os nichos:** na visão em lista, clique no título das colunas "Anúncios ativos na Biblioteca", "Lojas na amostra", "🛒 Dropshipping", "🚀 Escalando" ou "📈 Crescimento" (desde a varredura anterior) para ordenar do maior para o menor; clique de novo para inverter. "Ordenar e colorir por" e o botão **▼ Maior primeiro / ▲ Menor primeiro** só aparecem em segmentos com vários países (hoje a Europa), para ordenar e colorir a visão nichos × países; nos segmentos de 1 país a ordem é só pelos títulos das colunas.

**🎯 Lojas candidatas ao monitor** (aba "🎯 Lojas", ao lado de "📊 Nichos", dentro do Mercado): lojas 🛒 com sinais fortes, ainda não monitoradas, que aparecem em 3+ buscas ou têm produto escalado (3+ anúncios rodando há 30+ dias). **＋ Monitorar** abre o formulário de adicionar já preenchido e **Abrir biblioteca ↗** abre a busca pelo domínio da loja na Biblioteca de Anúncios. Cada cartão mostra também **quantos anúncios ativos a loja tem na Biblioteca** (busca pelo domínio, 1 crédito por loja), consultado automaticamente depois de cada varredura completa do mercado — ou na hora, em Actions → Run workflow com "Só atualizar a planilha" + "verificar_candidatas".

**🔎 Palavras-chave** (terceira aba do Mercado): termos que se repetem nos **textos** dos anúncios das lojas 🛒 dropshipping da varredura (não são as palavras usadas na busca). Entram só expressões de oferta e persuasão com 2+ palavras ("envío gratis", "geld terug") ou uma palavra com número de oferta ("X% korting", "X+X gratis") — palavras soltas ("entrega", "pago"), números sozinhos ("50%", "até 50%") e frases sem relação com oferta ficam de fora —, usadas por 3+ lojas, em 3+ nichos, e pelo menos 2× mais frequentes nas lojas dropshipping do que nas demais; números viram X ("50% off" → "X% off", "buy 2 get 1" → "buy X get X"). Na Europa os termos saem separados por país. Agrupados por tipo (💳 pagamento, 🚚 frete, 🎁 brinde, 💸 desconto, 🛡️ garantia, ⏳ urgência, ⭐ prova social). Clique em "Lojas", "Nichos" ou "× outras lojas" para ordenar do maior para o menor (de novo para inverter). Cada termo tem **Biblioteca ↗** (busca na Ad Library) e **＋ Monitorar** (cadastra como palavra-chave no país).

**Produto em várias buscas:** quando o mesmo produto aparece em outra busca do segmento (outro nicho ou, na Europa, outro país), ele ganha a linha "🧭 também em: …"; clicar abre os anúncios dele naquela busca. Liga quando há link ou anúncio em comum, ou criativo/nome quase igual na mesma loja (ex.: links traduzidos). Marketplaces, redes sociais e encurtadores (Temu, Shein, WhatsApp, fb.me...) ficam de fora, porque usam o mesmo link genérico para tudo.

**Marketplaces e redes sociais ficam de fora:** produtos anunciados só por Temu, Shein, AliExpress, Amazon, Walmart, perfis do Instagram/Facebook, WhatsApp, lojas de apps e encurtadores (fb.me, bit.ly...) não aparecem na planilha das palavras-chave nem na aba Mercado (listas `NOT_STORES`, `BIG_RETAIL` e `APP_HOSTS` no `monitor.py`; inclui grandes varejistas como Target, Home Depot, IKEA, MediaMarkt, Mercado Livre e links de afiliado da Amazon). Os dados continuam no banco.

**Armazenamento:** o mercado fica em `dados/mercado.db`, separado do monitor diário, com anúncios em formato enxuto. Varreduras com mais de 120 dias são apagadas automaticamente.

**Capas do mercado:** todo produto ganha capa (a do anúncio mais bem colocado, 200 px). Elas ficam no ramo **`capas-mercado`**, não no `main`: a cada varredura o ramo é recriado só com as capas dos produtos que estão na planilha, sem histórico. Capa de produto que saiu é apagada e não ocupa espaço. As capas da coleta diária continuam em `criativos/` no `main`.

## Adicionar, remover e coletar pela planilha

No topo da planilha, ao lado dos segmentos:

- **＋ Adicionar:** loja (site) ou palavra-chave no segmento aberto, com o país da busca. O nome de identificação é definido sozinho, com a mesma regra das entradas atuais: loja = nome do site (`m.alessntials.com` → "Alessntials"), palavra-chave = a própria palavra ("Car gadget free shipping"). Se esse nome já existir em outro segmento, a planilha acrescenta o país (ex.: "Car gadget free shipping US"). A planilha grava no `lojas.json` no formato certo e bloqueia nomes repetidos e entradas duplicadas.
- **× no card:** para de monitorar aquela loja ou palavra-chave. O histórico continua no banco; se adicionar de novo com o mesmo nome, ele volta.
- **⚡ Coletar agora:** coleta só o segmento aberto, cerca de 14 créditos por entrada. A planilha se atualiza sozinha em ~5–10 min.
- **Atualização automática:** toda mudança no `lojas.json` (pela planilha ou à mão) atualiza a planilha em ~2 min, sem gastar créditos. A nova entrada aparece como "aguardando a primeira coleta".

**Conectar (uma vez por navegador):** clique em ⚙ e siga os passos para criar um token *fine-grained* em https://github.com/settings/personal-access-tokens/new:
- **Repository access:** *Only select repositories* → `monitor-anuncios`.
- **Permissions → Repository permissions:** *Contents* = Read and write; *Actions* = Read and write.
- Cole o token na planilha. Ele fica salvo **só naquele navegador**, não vai para o repositório. Em outro computador ou no celular, cole de novo. Para revogar, apague o token em https://github.com/settings/personal-access-tokens.

## Segmentos (Fixora 🇺🇸, EUA 🇺🇸, Europa 🇪🇺, Brasil 🇧🇷)

O monitor é dividido em **segmentos**. Cada um tem suas próprias lojas, palavras-chave, produtos, evolução e sugestões, e a planilha tem um seletor no topo para trocar de segmento (o link guarda o segmento, ex.: `.../#europa`). Produtos só são juntados dentro do mesmo segmento.

| id | Nome | Países |
|---|---|---|
| `fixora` | Fixora 🇺🇸 | US |
| `eua` | EUA 🇺🇸 | US |
| `europa` | Europa 🇪🇺 | DE (Alemanha), FR (França), IT (Itália), ES (Espanha), NL (Holanda) |
| `brasil` | Brasil 🇧🇷 | BR |

Para criar outro segmento, copie um bloco em `lojas.json` e mude `id`, `nome` e `paises`.

## Adicionar ou remover lojas

Edite `lojas.json` no próprio GitHub (ícone de lápis) e coloque a loja na lista `"lojas"` do segmento certo:

```json
{
  "segmentos": [
    {
      "id": "fixora", "nome": "Fixora 🇺🇸", "paises": ["US"],
      "lojas": [
        {"nome": "Alessntials", "site": "m.alessntials.com", "pais": "US"},
        {"nome": "Nova Loja", "site": "novaloja.com", "pais": "US"}
      ]
    },
    {
      "id": "europa", "nome": "Europa 🇪🇺", "paises": ["DE", "FR", "IT", "ES", "NL"],
      "lojas": [
        {"nome": "Kostenloser Versand DE", "palavra_chave": "kostenloser Versand", "pais": "DE"}
      ]
    }
  ]
}
```

- `site`: o domínio para onde os anúncios levam (com ou sem `m.`/`shop.`). Todo anúncio que leva para esse site entra, venha da página que vier.
- `pais`: código de 2 letras do país da busca (`US`, `BR`, `DE`, `FR`, `IT`, `ES`, `NL`...). Na Europa, faça uma entrada por país, com a palavra-chave no idioma daquele país. Se omitido num segmento de um país só, usa o país do segmento.
- `nome` precisa ser único no arquivo inteiro, mesmo em segmentos diferentes (ex.: "Free shipping EUA" e "Frete grátis Brasil").
- Cuidado com as vírgulas: entre duas lojas vai vírgula; depois da última, não. Lojas novas aparecem na planilha como "aguardando a primeira coleta" até a próxima coleta.

**Palavras-chave** (anúncios de qualquer anunciante que usem o termo no texto):

```json
{"nome": "Car gadget free shipping", "palavra_chave": "car gadget free shipping", "pais": "US"}
```

- Por padrão as palavras podem aparecer em qualquer ordem. Para exigir a frase exata, acrescente `"frase_exata": true`.
- Na planilha, a palavra-chave aparece no filtro (grupo "Palavras-chave") e a coluna **Loja** mostra o site de quem está anunciando cada produto.
- Termos genéricos trazem anúncios sem relação; nomes de produto ou nicho funcionam melhor.
- **Palavras quebradas de propósito** ("Magnetic ph one hol der" = "Magnetic phone holder"): reconhecidas automaticamente, ignorando espaços, hífens, "2 in 1" e palavras de marca. Vale dentro de cada loja, entre lojas de uma palavra-chave e, na visão "Todas", entre lojas monitoradas diferentes (ex.: o mesmo produto na Eigoods e na Lifesparking vira uma linha "2 lojas"). Na visão "Todas", lojas monitoradas também são juntadas pelo criativo quase idêntico (ex.: "Heated shawl wraps" da Alessntials e "USB heated scarf" da Sakerplus, mesmo vídeo). Produtos com nome tirado do título do anúncio (ex.: "FLASH SALE 67% OFF") ficam de fora dessa regra. A busca da planilha também ignora espaços e hífens.
- **Lista "N lojas":** cada loja abre o link **principal** do produto nela (o destino mais usado pelos anúncios da loja), com o tipo de página (página de produto, advertorial…). Quando a loja usa outros links para o mesmo produto, aparece **"+N"**: passe o mouse (ou toque) para ver todos, cada um com o tipo e quantos anúncios usam. Parâmetros de rastreamento são removidos. Vale também para produtos de uma loja só: o "+N" aparece ao lado do nome da loja. O link embaixo do nome do produto é sempre o destino mais usado.
- **Mesmo produto em palavras-chave diferentes:** com o filtro em "Todas", vira uma linha só ("🔎 2 palavras-chave", lista ao passar o mouse), contando cada anúncio uma vez mesmo que apareça nas duas buscas. Escolhendo uma palavra-chave no filtro, aparece só o que veio daquela busca.
- **Mesmo produto em lojas diferentes vira uma linha só.** O monitor junta produtos de sites diferentes quando o criativo é praticamente idêntico (mesma imagem/quadro do vídeo, comparando forma e cor) ou quando os nomes no link têm 60%+ das palavras em comum. A coluna Loja mostra "N lojas" (passe o mouse para ver quais) e o botão Anúncios lista os anúncios de todas, com a loja de cada um.
- Remover uma loja do arquivo (ou pelo × na planilha) pausa a coleta e tira a loja da planilha, mas **mantém o histórico**. Para apagar o histórico de vez: `python scripts/monitor.py remove --name "Loja X"` com `ADS_MONITOR_DIR=dados`.

## Criativos

- Para cada anúncio novo, o robô salva a **imagem de capa** em miniatura (até 320 px, ~15–30 KB) na pasta `criativos/`. O relatório mostra essas miniaturas.
- O texto, título, botão, formato e link de destino de cada anúncio ficam no banco e em `relatorios/csv/anuncios.csv`.
- Para ver o anúncio completo (vídeo, carrossel), use o link **"ver anúncio"** do relatório: ele abre a Biblioteca de Anúncios e é permanente.
- Os links diretos de imagem/vídeo do Facebook **não** são guardados: eles expiram em poucos dias e contêm códigos longos que a proteção do GitHub confunde com senhas.
- Crescimento estimado da pasta: ~15–25 MB na primeira coleta e ~1–3 MB por dia depois. Se ficar grande, dá para reduzir o tamanho das miniaturas.

## Sinais de escala na planilha

Além do 🚀 (aumento rápido, aba Evolução), cada produto pode ter etiquetas na coluna **Sinal** (passe o mouse ou toque para ver o detalhe):

- **🔁 Duplicado** — 10+ duplicações somadas nos anúncios do produto (criativos replicados em vários conjuntos).
- **📄 Várias páginas** — anunciado por 3+ páginas diferentes.
- **⏳ Consolidado** — 3+ anúncios no ar há 30+ dias que continuam entre os de maior impressão (vencedor estável).

Esses sinais também aparecem nos cartões da Evolução, no topo da janela Anúncios, pesam na ordem das Lojas candidatas e o resumo diário lista os ⏳ consolidados de cada loja.

## Perfil das lojas (🛒 dropshipping, 🏷️ marca...)

Cada loja recebe uma etiqueta automática, calculada só com os anúncios já coletados (sem gastar créditos). Passe o mouse (ou toque) no ícone ao lado da loja para ver os motivos. O seletor **"Todos os perfis"** ao lado do filtro de lojas mostra só produtos (e sugestões) de um perfil — por exemplo, **🛒 Dropshipping**.

| Ícone | Perfil | Principais sinais |
|---|---|---|
| 🛒 | Dropshipping / venda direta | padrão para toda loja que não se encaixa nos outros perfis; reforçado por funil com advertorial (`/funnel/`, `/pages/news-`, `/lp/`), mesmos produtos que outras lojas, várias páginas anunciando (inclusive com nome de pessoa), subdomínio de funil (`m.`, `try.`, `go.`), copy de oferta |
| 🏷️ | Marca | página com muitas curtidas (50 mil+), página com o nome da loja, sem funil nem produtos compartilhados |
| 🏬 | Marketplace / grande varejo | Amazon, Walmart, Temu, AliExpress etc. |
| 📱 | App | maioria dos anúncios manda para loja de apps |
| 📋 | Captação de leads | maioria dos anúncios é formulário/cadastro, sem página de produto |
| 🎓 | Infoproduto | curso, e-book, mentoria, webinar |
| 📰 | Conteúdo / mídia | blog, notícias, sem venda direta |

As curtidas das páginas passam a ser guardadas a partir da próxima coleta, então o perfil 🏷️ Marca só começa a aparecer depois dela.

## Lojas candidatas da coleta diária

A aba **🎯 Lojas candidatas** (ao lado de "Produtos anunciados" e "Evolução") mostra as **10 lojas 🛒 dropshipping (sinais fortes)** encontradas nas palavras-chave da coleta diária que ainda não são monitoradas, ordenadas por sinais de escala (produtos escalando, crescimento de anúncios, produtos consolidados, várias páginas, criativos duplicados, presença em várias palavras-chave). Marcas, marketplaces, redes sociais e outras plataformas ficam de fora. Cada cartão mostra o **total de anúncios ativos na Biblioteca** em destaque (verificado a cada coleta, 1 crédito por loja), as palavras-chave onde a loja apareceu, os principais produtos (iguais juntados; clique para ver os anúncios), o gráfico de evolução, o botão **＋ Monitorar**, que abre o formulário de adicionar já preenchido, e **Abrir biblioteca ↗**, que abre na Biblioteca de Anúncios a busca pelo domínio da loja (o nome da loja no topo leva ao site).

## Custos

- **ScrapeCreators:** ~14 créditos por loja ou palavra-chave por dia (150 anúncios). Com 6 entradas (4 lojas + 2 palavras-chave): ~84/dia, ~2.500/mês, **~US$ 4,70/mês** (o pacote de US$ 47 dura ~10 meses). Cada entrada nova soma ~US$ 0,80/mês. A verificação das 10 sugestões soma ~10 créditos/dia (~US$ 0,55/mês).
- **GitHub Actions:** cada coleta leva poucos minutos (a primeira com capas, um pouco mais); cabe com folga nos 2.000 minutos/mês gratuitos de repositórios privados.
- O consumo de créditos de cada dia aparece no log da execução ("Créditos ScrapeCreators usados nesta coleta").

## Atualizar só a planilha (sem gastar créditos)

Em *Actions → Monitor de anúncios → Run workflow*, marque **"Só atualizar a planilha"** antes de clicar no botão verde. O robô republica a planilha com os dados já coletados, sem chamar a API (útil depois de mudanças visuais).

## Mudar horário ou tamanho da amostra

Em `.github/workflows/monitor.yml`:
- Horário: linhas `cron:` (horário UTC). A principal é `23 10 * * *` (07:23 em Brasília); `23 13` (10:23) e `23 17` (14:23) são **reservas**, porque o GitHub às vezes atrasa execuções agendadas em horas ou as descarta. Os disparos agendados pulam as lojas já coletadas no dia (`--skip-today`), então os reservas não gastam créditos à toa; a varredura de mercado também só roda uma vez por segunda-feira.
- Estrutura do workflow: `coletar` → `publicar` (coleta diária no ar) → `mercado` (verifica se há varredura pendente; se não, termina em segundos) → `publicar-mercado` (só quando houve varredura).
- Amostra: `--max-ads 150` (use sempre o mesmo valor; mudar distorce a comparação entre dias).

## Analisar com o Claude

Abra uma sessão do Claude com este repositório e pergunte, por exemplo: "o que mudou nos anúncios das lojas esta semana?", "quais produtos estão escalando na Sakerplus?", "quais produtos aparecem em mais de uma loja?". O Claude lê `relatorios/` e `dados/monitor.db`.

## Problemas comuns

- **Execução falhou em "Verificar chave da API":** o secret `SCRAPECREATORS_API_KEY` não foi criado (passo 3).
- **Falhou em "Salvar no repositório" (permission denied / 403):** falta a permissão de escrita (passo 4).
- **"Créditos da ScrapeCreators esgotados":** recarregue os créditos; o histórico não se perde, só aquele dia fica sem coleta.
- **Falhou em "Salvar no repositório" com "Push cannot contain secrets":** a proteção do GitHub achou algo parecido com uma senha. Abra o link que aparece no log, veja o trecho apontado e decida: se for um falso alarme, marque como tal no próprio GitHub; se tiver dúvida, peça ajuda ao Claude.
- **Falhou em "Publicar planilha no GitHub Pages":** o Pages não está ativado com a fonte *GitHub Actions* (passo 5) ou o repositório é privado sem GitHub Pro. A coleta e o histórico são salvos mesmo assim.
- **Uma loja veio com 0 anúncios:** a coleta é marcada como vazia e ignorada nos relatórios; confira se o domínio em `lojas.json` está certo.

## Mudar o perfil de uma loja

O perfil (🛒 dropshipping, 🏷️ marca, 🏬 marketplace…) é automático, pelos sinais dos anúncios. Para corrigir uma loja,
passe o mouse (ou toque) no ícone de perfil dela no painel → **Mudar perfil** e escolha o perfil, ou **Automático**
para voltar à classificação do sistema. A escolha fica em `perfis.json` (`{"perfis": {"site.com": "marca"}}`), vale para
todos os segmentos e, ao salvar, o painel é refeito sozinho (sem gastar créditos), recalculando % dropshipping dos nichos,
lojas candidatas e palavras-chave. Perfis aceitos: `dropshipping`, `provavel`, `marca`, `marketplace`, `app`, `leads`,
`infoproduto`, `conteudo`.

## Lojas sem anúncios

Quando a busca de uma loja passa a voltar sem nenhum anúncio dela (provável: anúncios ou páginas derrubados pela Meta),
o cartão da loja mostra **⚠️ sem anúncios ativos desde DD/MM**, e os números ficam os da última coleta com anúncios.
No primeiro dia vazio a loja é tentada em todos os disparos (pode ser falha momentânea); a partir do dia seguinte,
1 vez por dia. O aviso some sozinho quando a loja volta a anunciar.
