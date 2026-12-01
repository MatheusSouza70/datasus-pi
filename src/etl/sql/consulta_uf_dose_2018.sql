

select *
from datasus.IMUNOBIOLOGICOS_UNIDADE_DA_FEDERACAO_DOSE_ANO_MES
LIMIT 100;


with cubo_uf as (
    select 
        filtro_unidade_da_federacao                           as estado
        , data                                                as dt
        , filtro_dose                                         as tp_dose
        , Imunobiológicos                                     as vacina
        , if(Imunobiológicos = 'Influenza (INF)', 1, 0)       as fl_gripe
        , sum(doses)                                          as qtd_dose
    from datasus.IMUNOBIOLOGICOS_UNIDADE_DA_FEDERACAO_DOSE_ANO_MES
    -- where filtro_municipio is NULL
     
    group by 1,2,3,4,5
)

, cubo_anual_gripe as (
    select
        DATE_ADD(TB.dt, INTERVAL 12 MONTH) AS DT_DOSE
        , TB.* 
    from cubo_uf AS TB
    where fl_gripe = 1
)

select 
    ANUAL.DT_DOSE
    , CASE LOWER(TRIM(TB.estado))
        WHEN 'acre' THEN 'AC'
        WHEN 'alagoas' THEN 'AL'
        WHEN 'amapá' THEN 'AP'
        WHEN 'amazonas' THEN 'AM'
        WHEN 'bahia' THEN 'BA'
        WHEN 'distrito federal' THEN 'DF'
        WHEN 'espírito santo' THEN 'ES'
        WHEN 'goiás' THEN 'GO'
        WHEN 'maranhão' THEN 'MA'
        WHEN 'mato grosso' THEN 'MT'
        WHEN 'mato grosso do sul' THEN 'MS'
        WHEN 'minas gerais' THEN 'MG'
        WHEN 'pará' THEN 'PA'
        WHEN 'paraíba' THEN 'PB'
        WHEN 'paraná' THEN 'PR'
        WHEN 'pernambuco' THEN 'PE'
        WHEN 'piauí' THEN 'PI'
        WHEN 'rio de janeiro' THEN 'RJ'
        WHEN 'rio grande do sul' THEN 'RS'
        WHEN 'rondônia' THEN 'RO'
        WHEN 'roraima' THEN 'RR'
        WHEN 'santa catarina' THEN 'SC'
        WHEN 'sergipe' THEN 'SE'
        WHEN 'tocantins' THEN 'TO'
        WHEN 'são paulo' THEN 'SP'
        WHEN 'ceará' THEN 'CE'
        WHEN 'rio grande do norte' THEN 'RN'
        ELSE NULL
    END AS uf
    ,case
        when TB.estado in ('Acre', 'Amapá', 'Amazonas', 'Pará', 'Rondônia', 'Roraima', 'Tocantins')
            then 'Norte'
        when TB.estado in ('Alagoas', 'Bahia', 'Ceará', 'Maranhão', 'Paraíba', 'Pernambuco',
                    'Piauí', 'Rio Grande do Norte', 'Sergipe')
            then 'Nordeste'
        when TB.estado in ('Distrito Federal', 'Goiás', 'Mato Grosso', 'Mato Grosso do Sul')
            then 'Centro-Oeste'
        when TB.estado in ('Espírito Santo', 'Minas Gerais', 'Rio de Janeiro', 'São Paulo')
            then 'Sudeste'
        when TB.estado in ('Paraná', 'Rio Grande do Sul', 'Santa Catarina')
            then 'Sul'
        else 'Não identificado'
    end as regiao
    , if(TB.estado = 'São Paulo', 1, 0) as fl_sp
    , TB.* 
    , if(TB.fl_gripe = 1, TB.QTD_DOSE, 0) QTD_GRIPE
    , if(ANUAL.QTD_DOSE is null, 0, ANUAL.QTD_DOSE) AS QTD_PRAZO_GRIPE
    , if(ANUAL.QTD_DOSE is not null and TB.fl_gripe = 1
            , TB.qtd_dose - ANUAL.QTD_DOSE
            , NULL
        ) AS DIFF_GRIPE

from cubo_uf TB
LEFT join cubo_anual_gripe ANUAL
ON TB.DT = ANUAL.DT_DOSE
    AND TB.estado = ANUAL.estado
    AND TB.tp_dose = ANUAL.tp_dose
    AND TB.VACINA = ANUAL.VACINA
    AND TB.fl_gripe = ANUAL.fl_gripe

LIMIT 100
;