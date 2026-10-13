# ativar o painel automático

o pacote identifica o usuário pelo dono do repositório do perfil. você não precisa editar seu nome no código.

## 1. enviar os arquivos

extraia o zip e envie seu conteúdo para o repositório público que tem o mesmo nome do seu usuário. preserve as pastas, inclusive `.github`:

```text
README.md
assets/
  goth-banner.svg
  github-stats.svg
scripts/
  update_stats.py
.github/
  workflows/
    profile-stats.yml
.gitignore
```

se você já tem um `.gitignore`, acrescente as linhas do arquivo deste pacote ao seu. o `SETUP.md` é apenas este guia; seu envio é opcional.

## 2. criar a chave de leitura

abra [personal access tokens](https://github.com/settings/personal-access-tokens) e crie um **fine-grained personal access token**.

- **resource owner:** sua conta.
- **repository access:** `all repositories`, para incluir os atuais e os próximos repositórios dessa conta. você também pode selecionar apenas os que deseja contar.
- **repository permissions → contents:** `read-only`.
- **repository permissions → pull requests:** `read-only`.
- **metadata:** leitura, normalmente incluída automaticamente.

essa chave é usada apenas para consultar os dados. o próprio token do github actions salva o svg no repositório do perfil.

o total alcança os repositórios que a chave consegue acessar. repositórios privados de outro usuário ou organização podem exigir autorização e uma chave apropriada àquele proprietário. não conceda escrita à chave pessoal apenas para este painel.

veja a [documentação de personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).

## 3. cadastrar o secret

no repositório do perfil, abra:

`settings → secrets and variables → actions → new repository secret`

use exatamente:

- **name:** `PROFILE_STATS_TOKEN`
- **secret:** a chave que você acabou de criar.

não cole a chave no readme, no código ou em um commit.

## 4. executar pela primeira vez

abra `actions → atualizar estatísticas do perfil → run workflow → run workflow`.

depois disso, o workflow está configurado para executar diariamente, por volta de **03:17 no horário de são paulo**. o github pode atrasar execuções agendadas. a primeira atualização substitui os traços do painel pelos números reais.

o workflow usa a branch principal do repositório. se uma regra impedir commits diretos de automações, ajuste a permissão dessa regra para o repositório do perfil. se a chave expirar, renove o secret e execute novamente.

## como os números são calculados

- **repositórios próprios:** repositórios acessíveis pela chave e pertencentes à sua conta, incluindo forks.
- **repositórios contribuídos:** repositórios de outras contas em que a coleta encontra commits seus na branch principal ou pull requests de sua autoria. próprios e contribuídos são grupos distintos.
- **commits:** commits atribuídos pelo github à sua conta e presentes no histórico das branches principais dos repositórios encontrados. hashes repetidos entre forks são contados uma vez.
- **saldo de linhas:** linhas adicionadas menos linhas removidas nesses commits. o painel mostra também as duas parcelas. isso inclui arquivos de texto em geral, como código e documentação; não é uma contagem das linhas atualmente existentes no projeto.

branches não principais, repositórios apagados ou inacessíveis e commits que o github não associa à sua conta não entram nessa coleta. commits de um pull request ainda não incorporado à branch principal também não entram nos totais de commits e linhas.

o painel publica somente totais. nomes, código, caminhos e mensagens dos repositórios privados não são publicados. o cache usa identificadores em hash e contagens; ele não recebe a chave.

fontes: [histórico e autoria de commits](https://docs.github.com/en/graphql/reference/commits), [repositórios e contribuições](https://docs.github.com/en/graphql/reference/users), [agendamentos no github actions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule).

## conferir ou recalcular

para uma coleta completa, marque **recalcular todo o histórico** ao executar manualmente. o cache também é revalidado semanalmente. uma execução que falha preserva o painel anterior.

`assets/github-stats.json`, gerado junto do svg, contém apenas os totais e o método de cálculo. a prévia ilustrativa fornecida no chat usa dados de exemplo e não é o painel enviado no pacote.
