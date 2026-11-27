
-- vacinas por uf e data
select 
    filtro_unidade_da_federacao     as uf
    , data                          as dt
    , Imunobiológicos               as vacina
    , sum(doses)                    as qtd_dose
from datasus.IMUNOBIOLOGICOS_UF_MP_ANO_MES
where filtro_municipio is NULL
group by 1,2,3
;

-- vacinas por uf, dose, data > 2017
select     
    filtro_unidade_da_federacao    as uf
    , data                         as dt
    , Imunobiológicos              as vacina
    , filtro_dose                  as tipo_dose
    , sum(doses)                   as qtd_dose
from datasus.IMUNOBIOLOGICOS_UF_DOSE_ANO_MES 
group by 1, 2, 3, 4
;

select *
from datasus.IMUNOBIOLOGICOS_CAPITAL_DOSE_ANO_MES
LIMIT 100
;

select *
from datasus.IMUNOBIOLOGICOS_CAPITAL_DOSE_ANO_MES
LIMIT 100
;