# Pipeline de Extração e Ingestão de Dados — TabNet/DATASUS (PNI)

Este projeto automatiza a coleta e o processamento de dados históricos do **Programa Nacional de Imunizações (PNI — Doses Aplicadas)**, disponibilizados no portal **TabNet/DATASUS** (`bd_pni/dpnibr.def`).

O pipeline contempla a extração de metadados, o mapeamento de opções (De/Para), a coleta dos dados, o processamento dos arquivos HTML e CSV e a ingestão em banco de dados. Os arquivos podem ser armazenados localmente em CSV/SQLite, enquanto a infraestrutura de banco de dados utiliza **MySQL 8.4**, executado via Docker.

---

## Fluxo do Pipeline (Arquitetura)

```mermaid
flowchart TD
    A[(Portal TabNet / DATASUS)] -->|GET Página Principal| B[scraper_pg_inicial.py]
    B -->|filtros.csv / opcoes.csv / SQLite| C[create_table_selecao.py]
    C -->|DEPARA_*.csv| D[scraper_data_sus.py]
    A <-->|POST Botão 'Mostra'| D
    D -->|HTMLs Brutos| E[processa_html.py]
    D -->|CSVs Particionados| F[Notebooks ETL<br/>src/etl/]
    E -->|Validação / Conversão CSV| F
    E -.->|Quarentena<br/>html_sem_dados/| D
    G[.env] -.->|Credenciais| F
    G -.->|Configuração| H[(MySQL 8.4<br/>Docker)]
    F -->|Carga Estruturada| H
```

---

## Visão geral da estrutura

O projeto está organizado em etapas independentes, facilitando a manutenção, a execução e o reprocessamento dos dados.

```text
.
├── scraper_pg_inicial.py     # Extrai filtros, metadados e opções do TabNet
├── create_table_selecao.py   # Gera tabelas auxiliares De/Para
├── scraper_data_sus.py       # Realiza a coleta dos dados em lote
├── processa_html.py          # Processa HTMLs salvos e gera arquivos CSV
├── docker-compose.yml        # Configuração do MySQL 8.4 via Docker
├── .env                      # Variáveis de ambiente (não versionado)
├── init/                     # Scripts SQL executados na inicialização do banco
├── src/
│   └── etl/                  # Jupyter Notebooks de ETL e ingestão
└── data/
    ├── pg_inicial/           # HTML inicial, SQLite e arquivos De/Para
    └── dados/                # Dados coletados (HTML, CSV e arquivos sem dados)
```

## Componentes do pipeline

### 1. Extração dos metadados — `scraper_pg_inicial.py`

Acessa a página inicial do TabNet ou utiliza um arquivo HTML local para identificar os grupos de filtros disponíveis, como `Linha`, `Coluna`, `Medida`, `Período` e seleções `S1..Sn`.

Os metadados extraídos são exportados para arquivos CSV (`filtros.csv` e `opcoes.csv`) e para um banco SQLite (`tabnet_filtros.db`).

### 2. Geração das tabelas De/Para — `create_table_selecao.py`

Utiliza o arquivo `opcoes.csv` para gerar arquivos individuais por tipo de filtro, no formato `DEPARA_<KIND>_<FILTER_LABEL>.csv`.

Essa etapa organiza e padroniza as opções disponíveis, facilitando consultas e a parametrização das etapas seguintes.

### 3. Coleta dos dados — `scraper_data_sus.py`

Realiza requisições em lote ao TabNet, simulando o envio do formulário por meio do botão **"Mostra"**. A coleta percorre os períodos selecionados e combina os filtros informados.

O script também oferece mecanismos para tornar a execução mais resiliente:

* **Retry com backoff exponencial:** tenta novamente quando uma requisição falha.
* **Cooldown:** aguarda um intervalo maior em situações de instabilidade do servidor.
* **Retomada automática:** identifica combinações já baixadas e evita coletá-las novamente.

### 4. Processamento dos HTMLs — `processa_html.py`

Processa localmente os HTMLs coletados, extraindo os dados da função JavaScript `drawTable()` (Google Charts) e convertendo-os para CSV, sem necessidade de acessar novamente o TabNet.

O script valida a integridade dos dados numéricos, gera o relatório `relatorio_sem_dados.csv` e permite separar arquivos incompletos ou sem dados para uma eventual nova coleta.

### 5. Banco de dados e notebooks de ETL

O `docker-compose.yml` provisiona o **MySQL 8.4**, configurado por meio do arquivo `.env`.

Os notebooks responsáveis pelas etapas de ETL, consolidação e ingestão estão localizados em **`src/etl/`**. Eles utilizam os arquivos CSV gerados pelo pipeline e realizam a carga estruturada dos dados no MySQL, preparando a base para consultas e análises posteriores.

---

## Pré-requisitos

Antes de executar o projeto, verifique se os seguintes recursos estão instalados:

* **Python 3.10 ou superior**
* **Docker**
* **Docker Compose**

Instale as dependências utilizadas pelos scripts de coleta:

```bash
pip install requests beautifulsoup4
```

Para executar os notebooks de ETL e ingestão, também podem ser necessárias as seguintes bibliotecas:

```bash
pip install pandas sqlalchemy pymysql python-dotenv jupyter
```

---

## Configuração do banco de dados

### 1. Configure as variáveis de ambiente

Crie um arquivo `.env` na raiz do projeto com as credenciais e os parâmetros de conexão do MySQL:

```env
MYSQL_ROOT_PASSWORD=sua_senha_root
MYSQL_DATABASE=datasus_pni
MYSQL_USER=etl_user
MYSQL_PASSWORD=sua_senha_usuario
MYSQL_PORT=3306
TZ=America/Sao_Paulo
```

> **Importante:** mantenha o arquivo `.env` fora do controle de versão. Não compartilhe credenciais reais.

### 2. Inicie o container

Na raiz do projeto, execute:

```bash
docker compose up -d
```

### 3. Verifique o status do serviço

Confirme se o container está em execução e saudável:

```bash
docker compose ps
```

> **Observação:** os scripts SQL adicionados à pasta `init/` são executados automaticamente na primeira inicialização do volume `mysql_data`.

---

## Como executar o pipeline

Siga as etapas abaixo na ordem indicada para realizar a extração, o processamento e a ingestão dos dados.

### Etapa 1 — Extrair filtros e metadados

Execute o script para obter a estrutura de filtros e opções disponibilizada pelo TabNet:

```bash
python scraper_pg_inicial.py --out data/pg_inicial --format csv sqlite
```

Se você já tiver salvo o HTML da página inicial, poderá utilizá-lo diretamente:

```bash
python scraper_pg_inicial.py --html caminho/pagina.html
```

### Etapa 2 — Gerar as tabelas De/Para

Com os metadados extraídos, gere os arquivos auxiliares de cada filtro:

```bash
python create_table_selecao.py --input data/pg_inicial/csv/opcoes.csv --out data/pg_inicial/csv/depara
```

### Etapa 3 — Coletar os dados históricos

O script `scraper_data_sus.py` pode ser executado de duas maneiras.

**Modo interativo**

Inicia um fluxo guiado pelo terminal:

```bash
python scraper_data_sus.py
```

**Modo linha de comando (CLI)**

Permite informar diretamente os parâmetros da coleta. O exemplo abaixo consulta dados de imunobiológicos por ano/mês, a partir de 2019, considerando as UFs Acre e São Paulo e o filtro Dose:

```bash
python scraper_data_sus.py \
  --linha "Imunobiológicos" \
  --coluna "Ano/mês" \
  --periodo 2019 \
  --filtro "Unidade da Federação=Acre,São Paulo" \
  --filtro "Dose" \
  --yes
```

**Outras opções úteis**

* Filtrar por código IBGE/TabNet: `--filtro "Unidade da Federação=cod:35"`
* Simular a execução e visualizar os parâmetros sem enviar requisições: `--dry-run`
* Ajustar o intervalo entre requisições, o número de tentativas e o tempo de espera: `--delay 2.0 --retries 4 --cooldown 60`

Os arquivos coletados são organizados automaticamente por linha, coluna e período:

```text
data/
└── dados/
    ├── csv/
    │   └── LINHA-<x>/COLUNA-<y>/PERIODO-<z>/
    │       └── <AAAAMMDD_HHMMSS>__<FILTRO>-<ITEM>.csv
    └── html/
        └── LINHA-<x>/COLUNA-<y>/PERIODO-<z>/
            └── <AAAAMMDD_HHMMSS>__<FILTRO>-<ITEM>.html
```

### Etapa 4 — Validar e reprocessar os HTMLs (opcional)

Caso alguma requisição tenha gerado um HTML sem o CSV correspondente, ou se você quiser reconstruir os CSVs sem realizar novas requisições, execute:

```bash
python processa_html.py --out data/dados
```

Se forem identificados arquivos incompletos ou sem dados, o script poderá movê-los para uma área de quarentena:

```bash
python processa_html.py --out data/dados --mover-sem-dados
```

Após verificar o relatório `relatorio_sem_dados.csv`, os arquivos que precisarem de uma nova coleta poderão ser baixados novamente pelo `scraper_data_sus.py`.

### Etapa 5 — Executar os notebooks e realizar a ingestão

1. Certifique-se de que o MySQL esteja em execução:

   ```bash
   docker compose up -d
   ```

2. Abra a pasta **`src/etl/`** no Jupyter Notebook ou no VS Code.

3. Execute os notebooks conforme a sequência de processamento definida no projeto.

4. Os notebooks utilizam as variáveis de conexão definidas no `.env`, consolidam os CSVs armazenados em `data/dados/csv/` e realizam a ingestão dos dados no MySQL.

---

## Observações

* A coleta pode ser retomada sem baixar novamente combinações que já tenham sido processadas.
* Os HTMLs armazenados localmente podem ser reprocessados sem uma nova consulta ao TabNet.
* Os parâmetros de conexão com o banco devem ser mantidos no arquivo `.env`.
* A pasta `data/` concentra os arquivos intermediários e os resultados gerados pelas etapas do pipeline.